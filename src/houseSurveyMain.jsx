import { createRoot } from 'react-dom/client';
import { useEffect, useMemo, useRef, useState } from 'react';
import HouseSurveyMap from './HouseSurveyMap.jsx';
import AddressSurveyDemo from './AddressSurveyDemo.jsx';
import { addressSurveyDemoFor } from './surveyAddressDemo.js';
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
import './addressSurveyDemo.css';

const API = '/api/surveys';
const EMPTY_RECORDS = [];
const DRAFT_KEY = 'alamat.survey-draft.v1';
const PHASES = { partition: 'Mapping home outlines', capture: 'First round of photos', read: 'Reading numbers and taking more photos', report: 'Organizing evidence', complete: 'Survey complete' };
const ROUND_TITLES = { 1: 'Round 1 · Read gate numbers', 2: 'Round 2 · Check entrances and front doors', 3: 'Round 3 · Estimate missing numbers' };
const CHECK_STATES = { published: 'Saved to the address registry', already_verified: 'This entrance is already in the address registry',
  outside_registry: 'Review saved. The address falls outside the current pilot area.', unknown_street: 'Review saved. The street is missing from the address registry.',
  unsupported_number: 'Number saved as written. The registry cannot parse this format.', conflict: 'Review saved. The registry entry needs a separate check.',
  registry_unavailable: 'Review saved. The address registry is temporarily unavailable.', missing_evidence: 'Registry publishing requires the original photo.' };
const DRAW_GUIDE = { road: 'Click twice along the road centerline to mark the full length of this home\'s frontage.',
  split: 'Click both ends of a line that crosses the home outline.', pin: 'Click this home\'s arrival point on the map.', merge: 'Select the adjacent home outline to merge.' };
const START_BLOCKS = {
  authorization_pending: ['Live surveys are disabled', 'The survey service requires permission to capture and retain photos.'],
  missing_provider_configuration: ['Survey service setup is incomplete', 'Connect the survey service to Google satellite imagery, Street View, and the vision service.'],
  google_paused: ['Google Maps requests are paused', 'Resume Google requests to survey this area.'],
};
const REPLAY_STATES = {
  confirmed: 'Verified from the saved record', unassigned: 'Number ownership needs review', unreadable: 'Number unreadable',
  entrance_unseen: 'The archived photo does not show the entrance clearly', no_record: 'No archived photo',
};
const RECHECK_STATES = {
  matched: 'AI recheck matched the reported number', found: 'AI recheck found a number', different: 'AI read a different number',
  unreadable: 'AI could not read the number', wrong_house: 'AI could not determine which home the number belongs to',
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
    throw new Error(timeout.aborted ? 'The survey service timed out. Try again.' : 'Could not connect to the survey service.');
  }
  let data;
  try { data = await response.json(); } catch { throw new Error('Could not connect to the survey service.'); }
  if (!response.ok) throw Object.assign(new Error(data?.error?.message || 'The survey service is temporarily unavailable.'),
    { code: data?.error?.code, status: response.status });
  return data;
}

function localizePoint(point) {
  return point ? `${point.lat.toFixed(7)}, ${point.lng.toFixed(7)}` : 'Location pending';
}

function finished(run) {
  return run?.state === 'completed';
}

function PreviewStart({ run, starting, onStart }) {
  return run.previewRequestId && run.houses.length > 0 && <button type="button" className="primary" disabled={starting || GOOGLE_PAUSED}
      onClick={() => onStart({ requestId: run.previewRequestId, selection: run.selection, start: run.start })}>
      {starting ? 'Starting…' : 'Find house numbers'}</button>;
}

function SavedBoundaryResult({ run, selected, onSelect, onStart, starting }) {
  return <section className="draft-summary" aria-label="Saved home outlines">
    {!run.roofSummary && <p><strong>{run.houses.length} home outlines</strong>{run.gaps.length > 0 && ` · ${run.gaps.length} segments to review`}</p>}
    {selected ? <>
      <h2>{selected.order ? `Home ${selected.order}` : 'Segment to review'}</h2>
      {selected.issue ? <p>{selected.reason || 'The imagery did not establish this boundary.'}</p> : <BoundaryEvidence item={selected} />}
      <button type="button" className="subtle" onClick={() => onSelect(null)}>Back to outlines</button>
    </> : <p>Select an outline to see its gate and original Street View photos. Dashed lines mark unclear boundaries.</p>}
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
  no_verified_plate: 'The images do not show a readable house number for this home.',
  independent_view_unavailable: 'Only one archived view shows a clear number. Check the original and the close-up to confirm the entrance.',
  conflicting_reads: 'The photos produced different number readings.',
  duplicate_number: 'This number also appears at another home. Check which entrance it belongs to.',
};

function plateBoxStyle([left, top, right, bottom]) {
  return { left: `${left / 10}%`, top: `${top / 10}%`, width: `${(right - left) / 10}%`, height: `${(bottom - top) / 10}%` };
}

function HouseVerification({ item, labels }) {
  const check = item.predictionVerification;
  const reason = VERIFICATION_REASONS[check.reason] || labels[check.reason];
  const proofs = predictionEvidence(item);
  const explanation = check.observation && check.reason === 'unreadable' && reason
    ? `${reason.replace(/[.!?]$/, '')}. ${check.observation}` : check.observation || reason;
  return <section className="verification-house" aria-label="Verification of this home's estimate">
    <h4>{predictionCheckText(check)}</h4>
    {explanation && !['matched', 'corrected'].includes(check.status) && <p>{explanation}</p>}
    {proofs.map(({ attempt, original, crop, literal, box }, index) =>
      <div key={`${attempt}-${index}`} className="verification-proof">
        <a href={original} target="_blank" rel="noreferrer"><span className="shot-frame"><img src={original} loading="lazy" alt={`Verification evidence from original photo ${attempt}`} />
          {box && <span className="plate-mark" aria-label="Number location" style={plateBoxStyle(box)} />}</span>
          {attempt === check.bestAttempt && !crop ? 'Original Street View photo' : 'Original photo'} · {attempt} ↗</a>
        {crop && <a href={crop} target="_blank" rel="noreferrer"><img src={crop} loading="lazy" alt="Number close-up used for verification" />
          Number close-up{literal && ` · ${literal}`} ↗</a>}
      </div>)}
    {check.status === 'unverified' && !proofs.length && <p>No original Street View photo is available for review.</p>}
  </section>;
}

function CameraReflection({ item }) {
  const reflection = item.cameraReflection;
  if (!reflection?.technique) return null;
  const success = item.shots.find(shot => shot.attempt === reflection.evidenceAttempt && shot.sha256 === reflection.evidenceDigest);
  if (!success?.photoUrl) return null;
  const earlier = item.shots.find(shot => shot.attempt === reflection.contrastAttempt && shot.sha256 === reflection.contrastDigest);
  return <details className="camera-reflection">
    <summary>What worked at this home</summary>
    <p>{reflection.cue}</p><p>{reflection.technique}</p>
    {reflection.obstruction && <p>{reflection.obstruction}</p>}
    <a href={success.reading?.zoom?.detailUrl || success.photoUrl} target="_blank" rel="noreferrer">Original photo with a clear number ↗</a>
    {earlier?.photoUrl && <a href={earlier.photoUrl} target="_blank" rel="noreferrer">Compare with photo {earlier.attempt} ↗</a>}
  </details>;
}

function AppliedCameraLessons({ item }) {
  const uses = (item.cameraLessonUses || []).filter(use => use.active && use.technique &&
    (!use.batchId || use.batchId === item.predictionVerification?.batchId));
  if (!uses.length) return null;
  const sources = new Map(uses.map(use => [use.id, use]));
  return <details className="camera-reflection">
    <summary>Techniques used to photograph this home</summary>
    {[...sources.values()].map(use => <p key={use.id}>
      {use.technique}{' '}
      <a href={`/survey-evidence/${encodeURIComponent(use.sourceRun)}/houses/${encodeURIComponent(use.sourceHouse)}.html`}
        target="_blank" rel="noreferrer">Source · Home {use.sourceOrder} · Photo {use.evidenceAttempt} ↗</a>
    </p>)}
  </details>;
}

function KeyForm({ onSave }) {
  const [value, setValue] = useState('');
  return <form className="map-key-form" onSubmit={event => { event.preventDefault(); if (value.trim()) onSave(value.trim()); }}>
    <h2>Connect Google Maps</h2>
    <label htmlFor="maps-key">Maps JavaScript API browser key</label>
    <div className="inline">
      <input id="maps-key" type="password" autoComplete="off" value={value} onChange={e => setValue(e.target.value)} />
      <button className="primary" disabled={!value.trim()}>Connect</button>
    </div>
    <a href={googleLink('Taman Desa Temiang, Seremban, Malaysia')} target="_blank" rel="noreferrer">Open in Google Maps ↗</a>
  </form>;
}

function Photo({ shot, label, reason, trigger, zoomReason, onOpen, onZoom, zooming, busy, gate, gateProof, checkWholeFrame }) {
  const zoom = shot.reading?.zoom;
  const verifiedGate = gateProof && shot.attempt === gateProof.attempt;
  const neighborPhoto = gateProof && !verifiedGate && shot.reading?.reason === 'wrong_house' && zoom?.reason !== 'confirmed';
  const marks = neighborPhoto ? [] : [['Front door', shot.openings?.door], ['Gate', verifiedGate ? gate.gateBox : shot.openings?.gate], ['House number', shot.reading?.box]];
  const heading = verifiedGate ? 'This home\'s verified gate' : neighborPhoto ? (shot.attempt === 1 ? 'First view showed the neighboring home' : 'Photo may show the neighboring home') : label;
  const checkLabel = checkWholeFrame ? 'AI full-photo recheck' : 'AI recheck';
  return <article className="survey-shot" data-gate-proof={Boolean(verifiedGate)}>
    <h4>{gateProof && `Photo ${shot.attempt} · `}{heading}</h4>
    {verifiedGate && <p className="gate-cue">{gate.cue}</p>}
    {shot.search?.captureSource === 'native' && <small>Google Street View</small>}
    {shot.photoUrl && <SurveyPhotoPreview src={shot.photoUrl} label={`Enlarge photo ${shot.attempt}`} onOpen={onOpen} square>
      {marks.filter(([, box]) => box).map(([name, box]) => <span key={name} className={'plate-mark' + (name === 'House number' ? '' : ' opening')}
        title={name} style={plateBoxStyle(box)} />)}
    </SurveyPhotoPreview>}
    {zoom?.reason !== 'confirmed' && (neighborPhoto
      ? <p>This home's gate appears in photo {gateProof.attempt}.</p>
      : <p>{gateProof && shot.reading && 'Earlier reading · '}{reason}{shot.reading?.literal ? ` · ${shot.reading.literal}` : ''}</p>)}
    {shot.attempt > 1 && trigger && zoom?.reason !== 'confirmed' && <small>Previous photo · {trigger}</small>}
    {zoom && <div className="shot-zoom">
      {zoom.photoUrl && <SurveyPhotoPreview src={zoom.photoUrl} label={`Enlarge number close-up from photo ${shot.attempt}`} onOpen={onOpen} />}
      {zoom.detailUrl && <a href={zoom.detailUrl} target="_blank" rel="noreferrer">
        {zoom.detail?.purpose === 'obstruction_check' ? 'Original photo from another angle ↗' : 'Original Street View close-up ↗'}</a>}
      <p role="status">{zoom.reason === 'confirmed' ? <><strong>Number reread {zoom.literal}</strong>
        {zoom.streetMarking && <> · {zoom.streetMarking}</>}</> : <>
        {zoom.visiblePrefix && <><strong>Read clearly {zoom.visiblePrefix}…</strong> · </>}
        {zoom.candidate && <><strong>Read {zoom.candidate}</strong> · </>}{zoomReason}
      </>}</p>
    </div>}
    {onZoom && zoom?.reason !== 'confirmed' && <button type="button" className="shot-zoom-button"
      aria-label={`${checkLabel} · Photo ${shot.attempt}`} disabled={busy || zooming}
      onClick={onZoom}>{zooming ? 'Checking…' : checkLabel}</button>}
  </article>;
}

function readReplayPhoto(file) {
  if (!['image/jpeg', 'image/png', 'image/webp'].includes(file.type) || file.size > 2 * 1024 * 1024) {
    throw new Error('Choose a JPG, PNG, or WebP photo up to 2 MB.');
  }
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result);
    reader.onerror = () => reject(new Error('This photo could not be read.'));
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
  const submitLabel = rechecking ? 'Verify and save' : 'Save review';
  const busyLabel = rechecking ? 'AI is checking' : 'Saving';
  return <form className="review-form" aria-label={`Home ${house.order} · ${rechecking ? 'AI recheck' : issue ? 'Report an issue' : 'Confirm number'}`} onSubmit={async event => {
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
    <label>{issue || rechecking ? 'House number you saw (optional)' : 'Verified number (optional)'}
      <input name="literal" value={literal} onChange={event => setLiteral(event.target.value)} maxLength={35} disabled={saving} />
    </label>
    <label>{rechecking ? 'Location clue (optional)' : issue ? 'Describe the issue' : 'Note (optional)'}
      <textarea name="note" rows={2} required={issue} maxLength={500} disabled={saving}
        value={note} onChange={event => setNote(event.target.value)} />
    </label>
    {rechecking && <label>Photo you took or have permission to process{canRecheckStreet && ' (optional)'}
      <input type="file" name="photo" accept="image/jpeg,image/png,image/webp" required={!canRecheckStreet} disabled={saving} />
      <small>{canRecheckStreet ? 'Without an upload, AI checks the saved Street View angles.' : 'You can review the saved Street View photos here. Upload a photo for an AI recheck.'}</small>
    </label>}
    {error && <p className="service-message error" role="alert">{error}</p>}
    <div className="inline wrap">
      <button className="primary" disabled={saving}>{saving ? busyLabel : submitLabel}</button>
      {issue && <button type="button" disabled={saving} onClick={() => { setError(''); onRecheck(); }}>Recheck with these clues</button>}
      <button type="button" className="subtle" disabled={saving} onClick={onCancel}>Cancel</button>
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
      <h2><button type="button" aria-pressed={selected} onClick={() => onSelect(house.id)}>Home {house.order}</button></h2>
      <span className="muted">{captureReview ? (captureReview.literal ? 'Number read from the gatepost' : 'New photos need review')
        : <>{confirmedPlate && review ? 'Archived record · ' : ''}{REPLAY_STATES[house.state]}</>}</span>
    </div>
    {confirmedPlate && <div className="replay-confirmed-plate" role="status">
      <span>{review ? 'Manually verified number' : 'Number verified in the archived record'}</span><strong>{confirmedPlate}</strong>
    </div>}
    {house.literal && house.literal !== confirmedPlate && <p className="replay-literal">{house.state === 'confirmed' ? 'Archived number' : 'Possible number from the archived record'} <strong>{house.literal}</strong></p>}
    {house.additionalCandidate && house.additionalCandidate.literal !== confirmedPlate && <p className="replay-literal">
      Possible number from archived Street View <strong>{house.additionalCandidate.literal}</strong>{!review && ' · Needs review'}
    </p>}
    {captureReview?.literal && captureReview.literal !== confirmedPlate && <p className="replay-literal">
      Gatepost reading <strong>{captureReview.literal}</strong>
    </p>}
    {house.note && <p className="replay-note">{house.note}</p>}
    {captureReview && <details className="replay-disclosure">
      <summary>New photos ({captureReview.views.length})</summary>
      <p className="replay-note">{captureReview.note}</p>
      <ul className="replay-views">
        {captureReview.views.map(view => <li key={view.url}>
          <a href={view.url} target="_blank" rel="noreferrer">{view.label} ↗</a>
          <small>{view.date}</small>
        </li>)}
      </ul>
    </details>}
    {house.views.length > 0 && <details className="replay-disclosure">
      <summary>{captureReview ? 'Archived Street View angles' : 'Street View angles'} ({house.views.length})</summary>
      <ul className="replay-views">
        {house.views.map(view => <li key={view.url}>
          <a href={view.url} target="_blank" rel="noreferrer">{view.label} · Open Street View ↗</a>
          {view.date && <small>{view.date}</small>}
        </li>)}
      </ul>
    </details>}
    {review && (!confirmedPlate || review.note) && <div className="replay-review-result" data-issue={review.status === 'issue'} role="status">
      {!confirmedPlate && <p><strong>{review.status === 'confirmed' ? 'Manually verified' : 'Issue recorded'}</strong>
        {review.literal && ` · Reported number ${review.literal}`}</p>}
      {review.note && <p className="replay-note">{review.note}</p>}
    </div>}
    {recheck && <div className="replay-recheck-result" role="status">
      <p><strong>{RECHECK_STATES[recheck.state]}</strong>{recheck.literal && <> · <b>{recheck.literal}</b></>}</p>
      <p className="muted">{recheck.source === 'streetview' ? 'Saved Street View angles' : 'Uploaded photo'}{recheck.hint && ` · Reviewer clue ${recheck.hint}`}</p>
      {recheck.hintNote && <p className="replay-note">Location clue · {recheck.hintNote}</p>}
      {recheck.evidence && <p className="replay-note">{recheck.evidence}</p>}
    </div>}
    {house.reviewable && (editing
      ? <ReplayReviewForm house={house} status={editing} canRecheckStreet={canRecheckStreet && house.views.length > 0 && !captureReview}
        onSave={onSave} onRecheck={() => setEditing('recheck')} onCancel={() => setEditing('')} />
      : <div className="inline wrap replay-actions">
        <button type="button" onClick={() => setEditing('confirmed')}>Confirm</button>
        <button type="button" onClick={() => setEditing('issue')}>Report issue</button>
        <button type="button" onClick={() => setEditing('recheck')}>Recheck</button>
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
  return <section className="street-replay" aria-label="Street View and number replay">
    <div className="inspection-title">
      <p className="muted">{houses.length} homes · {withViews} with Street View · {reviewed} reviewed</p>
      <button type="button" className="subtle" onClick={onClose}>Back to outlines</button>
    </div>
    {surveyAction}
    {houses.length > 0 ? <ol className="replay-houses" aria-label="All homes in the replay">
      {houses.map(house => <ReplayHouse key={house.id} house={house} selected={house.id === selected}
        selectedRow={selectedRow} canRecheckStreet={canRecheckStreet} onSelect={onSelect} onSave={onSave} />)}
    </ol> : <p>No archived Street View photos or numbers for this area.</p>}
  </section>;
}

const cameraFeedback = {
  outside_frame: 'Target outside the frame', outside_house: 'The frame did not line up with this home',
  missing_region: 'No target location', same_view: 'This photo is already saved',
  visited_station: 'This viewpoint was already checked', unknown_station: 'This viewpoint is unavailable',
  unknown_action: 'The camera cannot perform this action', no_image: 'Google returned no photo',
  reframe_limit: 'This viewpoint has already been adjusted several times',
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
    <summary>AI photo capture</summary>
    <ol aria-label="AI camera actions">
      {first && <li><b>First facade photo</b><button type="button" className="subtle" onClick={() => openPhoto(first.photoUrl)}>View photo 1</button></li>}
      {steps.map(step => {
        const result = step.result;
        const photo = result.photo;
        const requested = cameraActionNames[step.requested.kind] || 'Request photo';
        const angle = Number.isFinite(step.requested.fov) ? ' · ' + step.requested.fov + '°' : '';
        let feedback = cameraFeedback[result.reason];
        if (result.minimumFov != null) feedback += ' · Widen this view to ' + result.minimumFov + '°';
        if (result.status === 'ready') {
          feedback = photo?.state === 'no_image' ? cameraFeedback.no_image : photo?.url
            ? (photo.source === 'static_fallback' ? 'Switched to static Google Street View' : 'Photo captured') + ' · ' + photo.fov + '°'
            : 'Waiting for photo';
        }
        return <li key={step.id}>
          <div><b>{step.repair ? 'Adjusted · ' : ''}{requested}{angle}</b>{feedback && <small>{feedback}</small>}</div>
          {photo?.url && <button type="button" className="subtle" onClick={() => openPhoto(photo.url)}>
            {result.status === 'reused' ? 'Reused photo' : 'View photo'} {photo.attempt}
          </button>}
        </li>;
      })}
      {confirmed && <li>
        <div><b>House number {item.result.plate}</b><small>The original and the close-up agree and show the number at this home.</small></div>
        {proof?.reading?.zoom?.photoUrl && <button type="button" className="subtle"
          onClick={() => openPhoto(proof.reading.zoom.photoUrl)}>View close-up</button>}
      </li>}
    </ol>
    {events.length > 0 && <details className="sdk-events"><summary>Model tool calls · {events.length}</summary>
      <ol>{events.map(event => <li key={event.id}><div><b>{cameraEventText(event)}</b>
        <small>{event.model} · {event.kind === 'tool_called' ? 'Called' : 'Returned'} · {event.tool}</small></div></li>)}</ol>
    </details>}
    {totals && <small className="camera-step-usage">{totals.requests} model requests · {(totals.inputTokens + totals.outputTokens).toLocaleString()} tokens</small>}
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
    <div className="inspection-title"><h2 tabIndex={-1} ref={heading}>{labels[item.issue]}</h2><button type="button" onClick={onClear} className="subtle">Back to homes</button></div>
    <p className="muted">{item.reason || (item.issue === 'satellite_gap' ? 'Google satellite imagery does not cover this area.' : 'Draw a divider or redraw the outline to survey the updated boundaries.')}</p>
    {!item.road && item.issue !== 'satellite_gap' && <button type="button" disabled={!editable} onClick={() => onTool('road')}>
      {road ? 'Redraw the frontage road' : 'Mark the frontage road'}</button>}
    {(item.road || road) && <div className="inline wrap">
      <button type="button" disabled={!editable} onClick={() => onTool('split')}>Draw a divider</button>
      <button type="button" disabled={!editable} onClick={() => onTool('merge')}>Merge</button>
      <button type="button" disabled={!editable} onClick={() => onTool('replace')}>Redraw outline</button>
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
    title: `Home ${item.order} · Photo ${shot.attempt}`,
  }));
  const pair = evidencePair(item.savedConfirmation ? { ...item, savedConfirmation: null } : item);
  for (const { src, title: name, original } of savedHousePhotos(item.savedConfirmation ? { ...item, savedConfirmation: null } : item)) {
    if (src && !gallery.some(photo => photo.src === src || photo.crop === src)) {
      gallery.push({ src, original, title: `Home ${item.order} · ${name}` });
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

  return <section className="inspection house-investigation" aria-label={'Home ' + item.order + ' survey details'}>
    <HouseholdTimeline house={item} run={run} labels={labels} disconnected={disconnected} mapReady={mapReady} mapPeek={mapPeek}
      onMap={onMap} onSelect={onSelect} onClear={onClear} onReturnToStory={onReturnToStory} onPhoto={openPhoto} pair={pair} heading={heading} />
    <div className="story-footer">
    <details className="story-records"><summary>Original photos and survey notes</summary>
    {item.previousOrders?.length > 1 && <p className="muted">Original homes {item.previousOrders.join(', ')} share one gate.</p>}
    {plate && plate === item.result?.plate && item.result.streetMarking && <p className="muted">Street label {item.result.streetMarking}</p>}
    <details className="house-source-details"><summary>Outline and number evidence</summary>
    <BoundaryEvidence item={item} />
    {item.predictionVerification && <HouseVerification item={item} labels={labels} />}
    {gate?.status === 'distinct' && <p className="muted">Street View shows separate gates for homes {gate.pairOrders.join(' and ')}.{' '}
      {gateProof?.photoUrl && <a href={gateProof.photoUrl} target="_blank" rel="noreferrer">View original photo ↗</a>}</p>}
    {item.result?.sharedGateWith && gate?.status !== 'distinct' && <p className="muted">The first photo and the photo for home {item.result.sharedGateWith} showed the same gate. The boundary needs review.</p>}
    {hint && <p className="muted">{hint.status === 'matched' ? `Independent reading matches the clue ${hint.expected}` :
      hint.status === 'different' ? `Independent reading found ${hint.observed}. You reported ${hint.expected}.` :
        `The recheck could not verify number ${hint.expected}`}</p>}
    <details className="entrance-record"><summary>Entrances and photo history</summary>
    <dl className="entrance-points">
      <div><dt>Street gate</dt><dd>{localizePoint(item.effective?.surface === 'gate' ? primary : item.entrance?.gate)}</dd></div>
      <div><dt>Front door</dt><dd>{localizePoint(item.effective?.surface === 'door' ? primary : item.entrance?.door)}</dd></div>
      <div><dt>Arrival point</dt><dd>{item.effective?.entranceStatus === 'verified' ? 'Verified' : primary ? 'Estimated' : 'Location pending'}</dd></div>
    </dl>
    <CameraReflection item={item} />
    <AppliedCameraLessons item={item} />
    </details>
    </details>
    {evidenceShots.length > 0 && <details className="shot-archive"><summary>All photos <span>{photos.length} original photos</span></summary>
    <div className="shot-list">{evidenceShots.map(shot => {
      const hasRegion = shot.reading?.box &&
        (shot.reading.belongs || shot.reading.reason === 'wrong_house' || shot.reading.gatepostCheck);
      const checkWholeFrame = !hasRegion && gateProof?.pose?.pano && shot.pose?.pano === gateProof.pose.pano;
      const canCheck = finished(run) && config.google === 'ready' && shot.photoUrl && (hasRegion || checkWholeFrame);
      return <Photo key={shot.attempt} shot={shot} gate={gate} gateProof={gateProof} checkWholeFrame={checkWholeFrame}
        onOpen={openPhoto}
        label={shot.role === 'exterior' && shot.attempt > 1 ? 'Follow-up · Full facade' : config.roles[shot.role]}
        trigger={labels[shot.trigger]} reason={labels[shot.reading?.reason] || labels[shot.state] || (shot.photoUrl ? 'Photo saved' : 'Waiting for photo')}
        zoomReason={labels[shot.reading?.zoom?.reason]} busy={busy} zooming={zooming === shot.attempt}
        onZoom={canCheck ? async () => {
          setZooming(shot.attempt);
          try { await onZoom(shot.attempt); } finally { setZooming(null); }
        } : undefined} />;
    })}</div></details>}
    <CameraSteps item={item} openPhoto={openPhoto} />
    {item.evidenceUrl && <a className="evidence-text" href={item.evidenceUrl} target="_blank" rel="noreferrer">Open this home's evidence ↗</a>}
    </details>
    {(editable || action) && <details className="story-manage"><summary>{canReview || action ? 'Review and correct' : 'Edit home outline'}</summary>
    {editable && <section className="story-outline-tools"><h3>Home outline</h3><div className="inline wrap outline-edits">
      <button type="button" disabled={!editable} onClick={() => onTool('split')}>Split</button>
      <button type="button" disabled={!editable} onClick={() => onTool('merge')}>Merge</button>
      <button type="button" disabled={!editable} onClick={() => onTool('replace')}>Redraw outline</button>
    </div></section>}
    {(canReview || action) && <section className="story-tools"><h3>Number review</h3>
    {!action && <div className="review-actions inline wrap" aria-label="Manual review">
      {!item.result?.plate && config.google === 'ready' && <button type="button" onClick={() => {
        setLiteral(item.result?.hintCheck?.expected || ''); setAction('recheck');
      }}>Ask AI to recheck</button>}
      {plate && <button type="button" onClick={() => begin('correct')}>Confirm this number</button>}
      {photos.length > 0 && <button type="button" onClick={() => begin('corrected')}>{item.result?.plate ? 'Correct number' : 'Enter number manually'}</button>}
      {photos.length > 0 && <button type="button" onClick={() => begin('located')}>Correct entrance</button>}
      <button type="button" onClick={() => begin('unreadable')}>Number cannot be verified</button>
      <button type="button" onClick={() => begin('rejected')}>Wrong home</button>
    </div>}
    {action === 'recheck' && <form className="review-form" onSubmit={async event => {
      event.preventDefault();
      if (await onRecheck(literal)) setAction('');
    }}>
      <label>House number you saw (optional)<input maxLength="35" value={literal} onChange={e => setLiteral(e.target.value)} /></label>
      <div className="inline"><button disabled={busy} className="primary">Start recheck</button>
        <button type="button" className="subtle" disabled={busy} onClick={() => setAction('')}>Cancel</button></div>
    </form>}
    {action && action !== 'recheck' && <form className="review-form" onSubmit={async event => {
      event.preventDefault();
      const ok = await onReview({ action, literal, attempt: Number(attempt), note, point: action === 'rejected' ? null : pin,
        surface, street, postcode, gateFreeConfirmed: gateFree, reason: negativeReason, reviewId: review?.id ?? null });
      if (ok) setAction('');
    }}>
      {action === 'unreadable' && <label>Reason<select aria-label="Reason" value={negativeReason} onChange={e => setNegativeReason(e.target.value)}>
        {unreadableReviewReasons.filter(key => labels[key]).map(key =>
          <option key={key} value={key}>{labels[key]}</option>)}
      </select></label>}
      {(action === 'corrected' || action === 'located') && <div className="inline wrap">
        {action === 'corrected' && <label>Number as written<input required maxLength="35" value={literal} onChange={e => setLiteral(e.target.value)} /></label>}
        <label>Supporting photo<select required value={attempt} onChange={e => setAttempt(e.target.value)}>
          {photos.map(shot => <option key={shot.attempt} value={shot.attempt}>Photo {shot.attempt}</option>)}
        </select></label>
      </div>}
      {['correct', 'corrected', 'located'].includes(action) && <>
        <div className="inline wrap">
          <button type="button" disabled={busy} aria-pressed={editing === 'pin'} onClick={() => onTool('pin')}>Mark arrival point on map</button>
          <label className="sr-only" htmlFor="arrival-kind">Entrance type</label>
          <select id="arrival-kind" value={surface} onChange={e => setSurface(e.target.value)}>
            <option value="gate">Street gate</option><option value="door">Front door without a gate</option>
          </select>
        </div>
        {pin && <p className="muted">{localizePoint(pin)}</p>}
        {pin && surface === 'door' && <label><input type="checkbox" checked={gateFree} onChange={e => setGateFree(e.target.checked)} />I checked that this home has no street gate</label>}
        {pin && run.source === 'google' && <div className="inline wrap">
          <label>Street name<input value={street} maxLength="120" onChange={e => setStreet(e.target.value)} /></label>
          <label>Postcode<input value={postcode} inputMode="numeric" maxLength="5" onChange={e => setPostcode(e.target.value)} /></label>
        </div>}
      </>}
      <label>Notes<textarea value={note} maxLength="1000" onChange={e => setNote(e.target.value)} rows="2" /></label>
      <div className="inline"><button disabled={busy || (action === 'located' && !pin) || (pin && surface === 'door' && !gateFree)} className="primary">Save review</button>
        <button type="button" disabled={busy} className="subtle" onClick={() => { setAction(''); onTool(null); }}>Cancel</button></div>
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
  const [addressPlayback, setAddressPlayback] = useState(null);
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
  const demoExample = demoMode ? addressSurveyDemoFor(query) : null;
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
  const recordScope = addressPlayback ? null : showRecorded ? 'alamat' : previewInput ? (runId || 'selection') : null;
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
    onClick={() => startSurvey(draft)}>{starting ? 'Starting…' : hasOldOutlines || canReplay ? 'Rerun survey' : 'Start survey'}</button>;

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
    }, err => setLoadError(err.status >= 400 && err.status < 500 ? err.message : 'Reconnecting to the survey service…'));
  }, [runId, busy, reconnected]);

  useEffect(() => {
    // A restored draft may have no in-memory outlines. Read its archive even if the
    // live service is slow or unavailable. Without a requestId this never starts a scan.
    if (!previewInput?.requestId || saved || showRecorded || addressPlayback) return undefined;
    return watchSurveyRead(async signal => {
      const { selection, start } = previewInput;
      const result = await request('/outline-preview', { selection, start, census: true }, signal);
      if (!signal.aborted) setRestoredReferences({ input: previewInput, saved: result.saved });
    }, () => {});
  }, [previewInput, saved, showRecorded, addressPlayback]);

  useEffect(() => {
    if (!previewInput || busy || showRecorded || addressPlayback) return undefined;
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
  }, [previewInput, config?.google, demoMode, previewRetry, busy, reconnected, showRecorded, addressPlayback]);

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
      setInfo(CHECK_STATES[change.registry?.status] || 'Review saved.');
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
        setDrawError(`You have reached ${MAX_POLYGON_POINTS} points. Click the start to close the area or undo the last point.`);
        return;
      }
      const corner = points.at(-1);
      if (corner && points.slice(0, -1).some(point => point.lng === corner.lng && point.lat === corner.lat)) {
        setDrawError('That point is already marked. Select a different point.');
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
    if (!tool || showRecorded || addressPlayback) return undefined;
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
  }, [tool, vertices, busy, config, selected, showRecorded, addressPlayback]);

  async function search(event) {
    event.preventDefault();
    const address = query.trim();
    if (!address || busy) return;
    if (demoExample) {
      setAddressPlayback(previous => ({ example: demoExample, session: (previous?.session ?? 0) + 1 }));
      return;
    }
    if (active) return;
    setAddressPlayback(null);
    if (showRecorded) showAlamatMap(false);
    setBusy(true); setError(''); setInfo('');
    try {
      const match = await request('/address', { address, countryCode: 'MY' });
      if (GOOGLE_PAUSED) {
        setLookup({ address, point: match.entrance, verified: match.status === 'resolved' });
        setInfo(match.status === 'resolved' ? 'Found a verified entrance in the address registry.' : 'The local registry has no verified entrance for this address.');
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
      setError(err.message || 'This address could not be located on the map. Try opening it in Google Maps.');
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
  let status = 'Select a survey area';
  if (run) status = verifying ? 'Verifying estimated numbers' : { outlined: 'Home outlines ready', paused: 'Paused', queued: 'Survey queued', failed: 'Survey failed', cancelled: 'Outline mapping canceled' }[run.state] ||
    ((run.phase === 'read' || run.phase === 'report') && ROUND_TITLES[run.readRound]) || PHASES[run.phase];
  else if (runId) status = 'Loading survey';
  else if (starting) status = 'Starting the survey';
  else if (drawingRange) status = 'Drawing the survey area';
  else if (draftReplay?.data && !editingDividers) status = 'Street View and number replay';
  else if (previewCancelled) status = 'Outline mapping canceled';
  else if (outlineReady) status = 'Home outlines ready';
  else if (analysis?.state === 'paused') status = 'Outline mapping paused';
  else if (outlinePending) status = 'Mapping home outlines';
  else if (draft) status = 'Survey area selected';

  const draftTimeline = !run && !runId && !draftReplay?.data && !drawingRange && !editingDividers && (scanning || (outlineReady && analysis));
  const showTimeline = Boolean(draftTimeline || (run && (run.state !== 'completed' || verifying)));
  const timelineDisconnected = Boolean(run ? loadError : preview?.disconnected);
  const cancelLabel = tool ? 'Cancel drawing' : runId ? 'Close current survey' : outlineReady ? 'Close outline results' : 'Clear area';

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
      <div className="brand"><span className="brand-icon" aria-hidden="true"><i /><i /><i /></span><b>alamat</b><span className="brand-caption">House survey{demoMode && ' · Demo'}</span></div>
      <form className="address-search" onSubmit={search}>
        <label className="sr-only" htmlFor="address-query">Search for a Malaysian address</label>
        <input id="address-query" placeholder="Enter a Malaysian address or street" value={query} maxLength="500" onChange={e => setQuery(e.target.value)} />
        <button disabled={busy || !query.trim() || (active && !demoExample)} title="Search address">Search</button>
      </form>
      <span className="brand-caption">Google Maps · Street View</span>
    </header>
    {addressPlayback ? <AddressSurveyDemo key={addressPlayback.session} example={addressPlayback.example}
      mapKey={mapKey} request={request} onClose={() => setAddressPlayback(null)} />
    : <main className={'workspace' + (run ? ' survey-workbench' : '')}>
      <section className="map-card" aria-label="Survey map and drawing tools">
        <div className={'map-toolbar' + (showRecorded ? ' recorded-toolbar' : '')}>
          <div className="inline">
            <button type="button" className="primary" disabled={!canDraw} aria-pressed={!showRecorded && drawingRange}
              onClick={() => { if (showRecorded) showAlamatMap(false); if (!drawingRange) resetEdit('frame'); }}>Draw area</button>
            <button type="button" aria-pressed={showRecorded} aria-controls="saved-alamats" title="View saved home outlines and numbers"
              onClick={() => showAlamatMap(!showRecorded)}>Alamat</button>
          </div>
          {showRecorded && <div className="recorded-map-controls">
            <label><input type="checkbox" checked={showRecordNumbers} onChange={event => setShowRecordNumbers(event.target.checked)} />Show numbers</label>
            <button type="button" disabled={!mapReady || !recordedItems?.length} onClick={fitAllRecords}>Fit all outlines</button>
          </div>}
          <button type="button" disabled={!mapReady} onClick={() => setBasemap(value => value === 'hybrid' ? 'roadmap' : 'hybrid')}>
            {basemap === 'hybrid' ? 'Street map' : 'Satellite'}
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
          {showRecorded ? <button type="button" className="map-cancel" aria-label="Close Alamat map" onClick={() => showAlamatMap(false)}>×</button> : <>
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
          {scanning && <div className="draw-controls frame-guide" aria-label="Outline mapping progress"><p className="draw-hint">
            {scanning.state === 'paused' ? 'Outline mapping paused' : scanning.state === 'failed' ? 'Outline mapping interrupted' : scanning.state === 'queued' ? 'Waiting to map outlines' : 'Mapping home outlines'}
            {Number.isInteger(scanning.partition?.roofReviews) ? ' · Matching roofs to gates' : scanning.partition?.segments ? ` · Street segments checked ${scanning.partition.segments.done} / ${scanning.partition.segments.total}`
              : ` · Satellite images ${scanning.progress.tiles} / ${scanning.partition?.total ?? '…'}`}
          </p></div>}
          {drawingRange && <div className="draw-controls frame-guide">
            <p className="draw-hint" role="status">Marked {vertices.length} points · {vertices.length < 3 ? 'Mark at least 3 points along the boundary' : 'Click the first point to close'}</p>
            {outlines?.houses.length > 0 && <p className="draw-hint">{outlines.houses.length} saved outlines</p>}
            {drawError && <>
              <p className="draw-error" role="alert">{drawError}</p>
              {vertices.length > 0 && <div className="draw-actions"><button type="button" onClick={() => addVertices(vertices.slice(0, -1))}>Undo last point</button></div>}
            </>}
          </div>}
          {editingDividers && <div className="draw-controls" aria-label="Draw dividers">
            <p className="draw-hint" role="status">{busy ? 'Checking divider lines'
              : vertices.length ? 'Click the other end of the divider' : 'Click both ends of the divider'}</p>
            {drawError && <p className="draw-error" role="alert">{drawError}</p>}
            <div className="draw-actions">
              {draft?.dividers?.length > 0 && <button type="button" disabled={busy}
                onClick={() => saveDividers(draft.dividers.slice(0, -1))}>Undo last divider</button>}
              <button type="button" disabled={busy} className="primary" onClick={() => resetEdit(null)}>Finish dividers</button>
            </div>
          </div>}
          {tool && !drawingRange && !editingDividers && <div className="draw-controls" aria-label="Drawing controls">
            <p className="draw-hint" role="status">{navigating ? 'Pan or zoom the map. Your points are saved.' : editingOutline
              ? `${vertices.length} points · ${vertices.length < 3 ? 'Mark at least 3 points along the boundary' : 'Click the first point to close, or drag points to adjust'}`
              : DRAW_GUIDE[tool]}</p>
            {drawError && <p className="draw-error" role="alert">{drawError}</p>}
            <div className="draw-actions">
              {editingOutline && <>
                <button type="button" disabled={!vertices.length || busy} onClick={() => addVertices(vertices.slice(0, -1))}>Undo last point</button>
                <button type="button" className="primary" disabled={vertices.length < 3 || busy}
                  aria-keyshortcuts="Enter" onClick={() => finishArea(vertices)}>Finish area</button>
              </>}
              {tool !== 'merge' && <button type="button" aria-pressed={navigating} onClick={() => setNavigating(value => !value)}>
                {navigating ? 'Resume drawing' : 'Pan map'}
              </button>}
            </div>
          </div>}
          </>}
        </HouseSurveyMap>
        <div className="map-footer">
          {showRecorded ? <span>Select a home outline to view its record. Dashed lines mark boundaries that still need verification.</span> : <>
          <span>{GOOGLE_PAUSED ? 'Google Maps requests are paused. Saved surveys are available.'
            : (run?.roofSummary || analysis?.roofSummary) ? 'Green dots mark gates. Green outlines show matched roofs. Dashed yellow outlines show possible roofs.'
            : scanning ? 'The green line marks the area. Green dots mark gates seen in Street View.'
            : features.some(item => item.savedOutlineRun) ? 'Saved outlines are matched to gates from this survey.'
            : run ? 'The green line marks the area. The outlines guide photo capture.'
            : demoMode ? (demoPreview && draft && !drawingRange
              ? 'The green line marks the area. Orange outlines need review.'
              : 'Demo · Close the area to see home outlines and sections to review.')
            : config?.google === 'authorization_pending' ? 'Google Maps is available. Outline mapping and photo capture are disabled.' : 'Draw around the homes you want to survey.'}</span>
          {savedHouseCount > 0 && <span className="map-plate-key saved-boundary-key"><i aria-hidden="true" />Saved home outlines · {savedHouseCount}</span>}
          {scanning && features.some(item => item.provisional && !item.issue) && <span className="map-plate-key satellite-boundary-key"><i aria-hidden="true" />Satellite candidates</span>}
          {features.some(item => item.confirmedPlate) && <span className="map-plate-key"><i aria-hidden="true" />Verified number</span>}
          {features.some(item => item.visiblePrefix) && <span className="map-plate-key partial"><b aria-hidden="true">…</b>Partial number</span>}
          {features.some(item => item.predictedPlate) && <span className="map-plate-key"><b aria-hidden="true">≈</b>Estimated number</span>}
          {run?.parentId && <button type="button" className="subtle" disabled={busy} onClick={() => openSurvey(run.parentId)}>View survey before corrections</button>}
          {run?.revisions?.map((id, index) => <button type="button" className="subtle" key={id} disabled={busy} onClick={() => openSurvey(id)}>Survey revision {index + 1}</button>)}
          {lookup && <a href={googleLink(lookup.address)} target="_blank" rel="noreferrer">{lookup.verified ? 'Verified entrance' : 'View in Google Maps'} ↗</a>}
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
      <aside hidden={showRecorded} className={run ? 'survey-panel run-panel' : 'survey-panel'} data-inspecting={Boolean(selectedItem && config && !tool)} data-story={inspectingHouse} data-live={showTimeline} data-map-peek={Boolean(inspectingHouse && focus?.fromStory)} aria-label="Survey results">
        {!inspectingHouse && <div className="panel-heading"><div>
          {!run && !showTimeline && <p className="eyebrow">{demoMode && !runId ? 'Demo' : 'Survey results'}</p>}
          <h1>{showTimeline ? 'AI survey progress' : run ? 'House number results' : status}</h1></div>
          {historyPicker}
        </div>}
        {run && !inspectingHouse && !showTimeline && <SurveyContext run={run} status={status} />}
        {selectedRecord && <p className="progress-line" role="status">{selectedRecord.confirmedPlate ? `Saved number ${selectedRecord.confirmedPlate}` : 'Saved home outline'}
          {selectedRecord.recordRun && <a href={`/survey-evidence/${selectedRecord.recordRun}/houses/${selectedRecord.houseId}.html`} target="_blank" rel="noreferrer"> View original survey evidence ↗</a>}</p>}
        {runId && sessionDraft && !inspectingHouse && <button type="button" className="subtle" disabled={busy} onClick={returnToDraft}>
          Back to survey area
        </button>}
        {error && <p className="service-message error" role="alert">{error}</p>}
        {(loadError || serviceError) && !(showTimeline && timelineDisconnected) && <p className="service-message error" role="alert">{loadError || serviceError}</p>}
        {info && <p className="service-message" role="status">{info}</p>}
        {run?.problem && <p className="service-message error" role="alert">{run.problem.message}</p>}
        {starting ? <div className="start-message" role="status"><strong>Connecting to the survey service</strong></div>
          : blocked && (closedDraft || ((finished(run) || savedBoundaryView) && startBlocked)) ? <div className="start-message blocked" role="status">
            <strong>{startBlocked ? 'Survey has not started' : blocked[0]}</strong><p>{blocked[1]}</p>
          </div> : null}
        {inspectingHouse && inspector}
        {savedBoundaryView && !inspectingHouse ? <>
          <SurveyTimeline run={run} disconnected={timelineDisconnected} />
          <SavedBoundaryResult run={run} selected={selectedItem} onSelect={select} onStart={startSurvey} starting={starting} />
        </>
          : run ? <HouseSurveyResults key={run.id} run={displayRun} model={config?.model} selected={selectedItem?.id} selectedBoundary={selectedBoundary} merging={tool === 'merge'}
          active={active} verifying={verifying} busy={busy} starting={starting} googleReady={config?.google === 'ready'}
          storyContext={inspectingHouse && <>{historyPicker}
            {sessionDraft && <button type="button" className="subtle" disabled={busy} onClick={returnToDraft}>Back to survey area</button>}
            {savedBoundaryView && <PreviewStart run={run} starting={starting} onStart={startSurvey} />}</>}
          googlePaused={GOOGLE_PAUSED} labels={labels} disconnected={timelineDisconnected} showTimeline={showTimeline} onControl={control}
          onVerify={verifyPredictions} onRerun={() => startSurvey(run)} onSelect={select} /> : runId ? (!loadError && <p className="progress-line" role="status">Loading survey progress…</p>) : drawingRange ? null
          : draftReplay?.data && !editingDividers ? <StreetReplay houses={draftReplay.data.houses} selected={selected}
            canRecheckStreet={config?.google === 'ready'} surveyAction={draftSurveyAction} onSelect={select} onSave={saveReplayHouse}
            onClose={() => { setReplay(null); setSelected(null); }} />
          : draft ? <section className="draft-summary" aria-label="Saved survey area">
          {draftTimeline && <SurveyTimeline run={draftTimeline} disconnected={timelineDisconnected} />}
          <div className={draftTimeline ? 'timeline-controls' : 'draft-tools'}>
            {!editingDividers && <div className="inline wrap draft-actions">
              {boundaryControl && !blocked && <button type="button" className="primary"
                disabled={busy} onClick={() => controlBoundary(boundaryControl)}>{boundaryControl === 'pause' ? 'Pause outline mapping' : 'Resume outline mapping'}</button>}
              {outlineReady && analysis.houses.length > 0 ? <button type="button" className="primary" disabled={busy || GOOGLE_PAUSED}
                onClick={() => startSurvey(draft)}>{starting ? 'Starting…' : 'Find house numbers'}</button> : draftSurveyAction}
              {canReplay && <button type="button" disabled={busy || draftReplay?.loading}
                onClick={openStreetReplay}>{draftReplay?.loading ? 'Loading archived records…' : 'View Street View and numbers'}</button>}
              {canDivide && <button type="button" disabled={!canDraw}
                onClick={() => resetEdit('dividers')}>{manualPreview ? 'Continue drawing dividers' : 'Draw dividers'}</button>}
              {previewIssue && !boundaryControl && !blocked && !previewCancelled && <button type="button" disabled={busy}
                onClick={() => setPreviewRetry(count => count + 1)}>Retry outline mapping</button>}
            </div>}
            <details className="run-process draft-area-details">
              <summary>Area details</summary>
              <dl className="draft-details">
                <div><dt>Boundary points</dt><dd>{draft.selection.coordinates[0].length - 1}</dd></div>
                <div><dt>Starting point</dt><dd>{localizePoint(draft.start)}</dd></div>
              </dl>
            </details>
          </div>
          <div className="outline-summary" role="status">
            {demoPreview ? <strong>Some home boundaries need review</strong>
              : manualPreview ? <strong>Manual dividers · {outlines.houses.length} segments</strong>
              : outlines?.houses.length > 0
              ? outlineReady ? null : <strong>Saved survey outlines · {outlines.houses.length} candidates</strong>
              : outlineReady ? null
              : reviewRequired ? <strong>This row's outlines need review to establish the number of homes.</strong>
              : !scanning && preview?.saved && !outlinePending ? <p>No archived outlines in this area.</p> : null}
            {!demoPreview && !outlines?.roofSummary && outlines?.gaps.length > 0 && (!reviewRequired || outlines.gaps.length > 1) && <p>{outlines.gaps.length} orange segments need review</p>}
            {demoPreview && <>
              <p>{outlines.archiveCount > 0 ? `Found ${outlines.archiveCount} archived home outlines.` : 'No archived outlines found.'} There may be homes in gaps inside the green boundary.</p>
              {outlines.gaps.length > 0 && <p>Orange outlines mark {outlines.gaps.length} areas to review.</p>}
              {outlines.roofCount > 0 && <label className="roof-reference-toggle">
                <input type="checkbox" checked={showRoofReferences} onChange={event => setShowRoofReferences(event.target.checked)} />
                Show roof references ({outlines.roofCount})
              </label>}
              {outlines.coverage === 'partial' && <p>The demo data covers only part of this area.</p>}
              {hasRoofGuides && <p>Roof references show where buildings are located. <a href="https://developers.google.com/earth-engine/datasets/catalog/GOOGLE_Research_open-buildings_v3_polygons" target="_blank" rel="noreferrer">{outlines.attribution}</a></p>}
            </>}
            {demoMode && !draft.census && preview?.saved && !preview.demo && !preview.analysis && <p>The demo building data covers Taman Desa Temiang.</p>}
            {archivedPreview && outlines.houses.length > 0 && <p>The map shows the saved outlines available for this area.</p>}
            {archivedPreview && outlines.streets?.length > 0 && <details className="outline-coverage">
              <summary>{outlines.streets.length} streets with archived outlines</summary>
              <p>{outlines.streets.toSorted((a, b) => a.localeCompare(b, 'en-MY', { numeric: true })).join(', ')}</p>
            </details>}
            {selectedGap && <p role="status">{selectedGap.reason || 'Street View evidence is insufficient to map separate homes here.'}</p>}
            {selectedOutline ? <p><strong>{selectedOutline.manual ? 'Selected segment' : 'Selected home'} {selectedOutline.order}
              {selectedOutline.confirmedPlate && ` · No. ${selectedOutline.confirmedPlate}`}</strong></p>
              : !selectedGap && outlines?.houses.length > 0 && !editingDividers && <p>Zoom in or select an outline to see its {manualPreview ? 'segment number' : 'home order in the survey'}.</p>}
            <BoundaryEvidence item={selectedOutline} />
            {outlineReady && <a className="subtle" href={'?survey=' + analysis.id}>Open the saved home outlines ↗</a>}
            {frontageReview.length > 0 && <p className="frontage-review">Review the updated street-facing boundaries for {frontageReview.length === 1 ? 'home' : 'homes'} {frontageReview.map(house => house.order).join(', ')}.</p>}
            <BoundaryEvidence item={selectedBoundary} />
            {selectedBoundary?.issue && <p>{selectedBoundary.reason || labels[selectedBoundary.issue]}</p>}
            {!scanning && !preview && <p>Loading home outlines…</p>}
          </div>
          {previewIssue && !timelineDisconnected && <p className="service-message error" role="alert">{previewIssue}</p>}
          {draftReplay?.error && <p className="service-message error" role="alert">{draftReplay.error}</p>}
        </section> : <div className="getting-started">
          <h2>Select Draw area and click around the homes</h2>
          <p>{config?.google === 'ready' ? 'Click the first point to close the area. Gates and outlines will appear as they are checked. Select a home to see the evidence.' : 'Click the first point to close the area and see the saved outlines.'}</p>
          {lookup && <p>{lookup.verified ? 'Found a verified entrance in the address registry.' : 'Draw an area around the homes near the search result.'}</p>}
        </div>}
        {!inspectingHouse && inspector}
      </aside>
    </main>}
  </div>;
}

createRoot(document.getElementById('root')).render(<Alamat />);
