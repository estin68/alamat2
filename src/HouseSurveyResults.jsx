import { useEffect, useRef, useState } from 'react';
import { ArrowClockwiseIcon } from '@phosphor-icons/react/dist/csr/ArrowClockwise';
import { ArrowSquareOutIcon } from '@phosphor-icons/react/dist/csr/ArrowSquareOut';
import { CaretDownIcon } from '@phosphor-icons/react/dist/csr/CaretDown';
import { CaretRightIcon } from '@phosphor-icons/react/dist/csr/CaretRight';
import { ClockCounterClockwiseIcon } from '@phosphor-icons/react/dist/csr/ClockCounterClockwise';
import { FunnelSimpleIcon } from '@phosphor-icons/react/dist/csr/FunnelSimple';
import { ImagesIcon } from '@phosphor-icons/react/dist/csr/Images';
import { MagnifyingGlassIcon } from '@phosphor-icons/react/dist/csr/MagnifyingGlass';
import { XIcon } from '@phosphor-icons/react/dist/csr/X';
import { countOutcomes, filterHouses, houseOutcome, outcomeLabels, plateLabel } from './surveyHouseOutcomes.js';
import { predictionBatchStatus } from './surveyPredictionVerification.js';
import { gatePhotoUrls, photoGatePosts } from './surveyHouseEvidence.js';
import { surveyTimeline } from './surveyTimeline.js';
import SurveyTimeline from './SurveyTimeline.jsx';
import { GatePosts } from './SurveyPhotoViewer.jsx';

function surveyDate(timestamp) {
  if (!timestamp) return '';
  return new Date(timestamp * 1000).toLocaleString('en-MY', {
    month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit',
  });
}

export function SurveyHistory({ histories, current, starting, onChange }) {
  return <label className="result-history">
    <ClockCounterClockwiseIcon size={17} aria-hidden="true" /><span>Survey history</span>
    <CaretDownIcon size={12} aria-hidden="true" />
    <select aria-label="Survey history" value={current || ''} disabled={starting || !histories.length}
      onChange={event => { if (histories.some(entry => entry.id === event.target.value)) onChange(event.target.value); }}>
      <option value="" disabled>{histories.length ? 'Choose a survey' : 'No survey history'}</option>
      {current && !histories.some(entry => entry.id === current) && <option value={current}>Current survey</option>}
      {histories.map(entry => <option key={entry.id} value={entry.id}>
        {surveyDate(entry.createdAt)}{entry.source === 'google' ? ' · Google' : ''}{entry.id === current ? ' · Current survey' : ''}
      </option>)}
    </select>
  </label>;
}

export function SurveyContext({ run, status }) {
  const streets = [...new Set(run.houses.map(house => house.street?.trim()).filter(Boolean))];
  const place = streets.length > 1 ? `${streets[0]} · ${streets.length} streets` : streets[0];
  return <div className="result-context">
    <span className="run-place" title={streets.join(', ') || undefined}>{place || surveyDate(run.createdAt)}</span>
    <span className="run-state" data-state={run.state}><i aria-hidden="true" />{status}</span>
  </div>;
}

function BatchProgress({ batch, state }) {
  const status = predictionBatchStatus(batch, state);
  const phase = { queued: 'Queued', running: 'Checking', paused: 'Paused', failed: 'Interrupted',
    complete: 'Complete', completed: 'Complete' }[status];
  const results = [[batch.matched, 'matched'], [batch.corrected, 'corrected'],
    [batch.unverified, 'unverified'], [batch.conflict, 'conflicting']]
    .filter(([value]) => value > 0).map(([value, text]) => value + ' ' + text);
  return <div className="batch-trace" aria-label="Estimated number verification progress">
    <p><strong>Checking estimates{phase && ' · ' + phase}</strong><span>{batch.done} / {batch.total} homes</span></p>
    {['queued','running','paused'].includes(status) && <progress aria-label="Estimated numbers checked" max={batch.total || 1} value={batch.done} />}
    {results.length > 0 && <p>{results.join(', ')}</p>}
  </div>;
}

function RunControls({ run, active, verifying, counts, busy, starting, googleReady, googlePaused, onControl, onVerify, onRerun }) {
  const done = run.state === 'completed';
  const predicted = counts.predicted + run.houses.filter(house => house.savedConfirmation
    && houseOutcome({ ...house, savedConfirmation: null }).kind === 'predicted').length;
  const mayVerify = done && !verifying && run.source === 'google' && predicted > 0;
  return <div className="run-controls">
    {active && <button type="button" disabled={busy} onClick={() => onControl('pause')}>{verifying ? 'Pause verification' : 'Pause survey'}</button>}
    {run.state === 'paused' && <button type="button" className="primary" disabled={busy} onClick={() => onControl('resume')}>
      {predictionBatchStatus(run.predictionVerification, run.state) === 'paused' ? 'Resume verification' : 'Resume survey'}</button>}
    {mayVerify && <button type="button" className="primary verify-estimates" disabled={busy || googlePaused || !googleReady}
      onClick={onVerify}><MagnifyingGlassIcon size={17} aria-hidden="true" />Verify {predicted} estimated numbers</button>}
    {done && !verifying && <button type="button" disabled={busy || googlePaused} onClick={onRerun}>
      <ArrowClockwiseIcon size={16} aria-hidden="true" />{starting ? 'Starting…' : 'Rerun survey'}</button>}
  </div>;
}

export function BoundaryEvidence({ item }) {
  const boundary = item?.gateBoundary;
  const urls = gatePhotoUrls(boundary);
  if (!urls.length) return null;
  return <div className="boundary-evidence">
    <a className="gate-reference-photo" href={urls[0]} target="_blank" rel="noreferrer">
      <img src={urls[0]} alt={item.order ? `Street gate for home ${item.order}` : 'Street gate for the selected home'} loading="lazy" />
      <GatePosts posts={photoGatePosts(item, urls[0])} /></a>
    <div><strong>{item.boundaryStatus === 'roof_matched' ? 'Gate matched to roof' : 'Street gate located'}</strong>
      {item.boundaryStatus === 'gate_only' && <p>The roof boundary still needs review. The map marks the gate.</p>}<p>{boundary.pairingCue || boundary.cue}</p>{!item.boundaryStatus && boundary.divider && <p>{boundary.divider}</p>}
      {boundary.point && <p>Gate coordinates {boundary.point.lat.toFixed(7)}, {boundary.point.lng.toFixed(7)}</p>}
      {Boolean(boundary.uncertainEdges?.length) && <p>Dashed lines mark boundaries that are unclear in the imagery.</p>}
      {urls.map((url, index) => <p key={url}><a href={url} target="_blank" rel="noreferrer">
        {urls.length > 1 ? `Original gate photo ${index + 1}` : 'View original gate photo'} ↗</a></p>)}
    </div>
  </div>;
}

function RunProcess({ run, model, showTimeline }) {
  const { progress, usage, predictionVerification: batch } = run;
  const photos = (usage?.photo || 0) + (usage?.native_photo || 0);
  return <details className="run-process" key={showTimeline ? 'live' : 'finished'}>
    <summary><CaretRightIcon size={13} weight="bold" aria-hidden="true" />{showTimeline ? 'Survey details' : 'Survey progress'}</summary>
    {!showTimeline && <SurveyTimeline run={run} />}
    <dl>
      {model && <div><dt>Model for the next photo analysis</dt><dd>{model}</dd></div>}
      {progress.tiles > 0 && <div><dt>Satellite images analyzed</dt><dd>{progress.tiles}</dd></div>}
      <div><dt>First views processed</dt><dd>{progress.captured} / {progress.total} homes</dd></div>
      <div><dt>House numbers checked</dt><dd>{progress.read} / {progress.total} homes</dd></div>
      {photos > 0 && <div><dt>Photo requests</dt><dd>{photos}</dd></div>}
    </dl>
    {batch && <BatchProgress batch={batch} state={run.state} />}
  </details>;
}

function HouseholdRow({ house, labels, selected, onSelect }) {
  const { kind, plate, reason } = houseOutcome(house);
  const pending = house.captureDone ? 'Waiting to read the number' : 'Waiting for a photo';
  const value = plateLabel(kind, plate);
  return <li><button className="door-row" type="button" data-kind={kind} data-house={house.id}
    aria-current={house.id === selected ? 'true' : undefined} onClick={() => onSelect(house.id)}>
    <span className="door-order">Home {house.order}</span>
    {value ? <strong className="door-number">{value}</strong>
      : <span className="door-reason">{labels[reason] || (kind === 'pending' ? pending : 'No verifiable number')}</span>}
    <span className={'outcome-label ' + kind}>{house.savedConfirmation ? 'Verified from a saved record' : outcomeLabels[kind]}</span>
    <CaretRightIcon className="door-link" size={15} aria-hidden="true" />
  </button></li>;
}

export function HouseSwitcher({ houses, selected, onSelect }) {
  const current = useRef(null);
  const strip = useRef(null);
  useEffect(() => {
    if (!current.current || !strip.current) return;
    const container = strip.current.getBoundingClientRect();
    const item = current.current.getBoundingClientRect();
    if (item.bottom > container.bottom) strip.current.scrollTop += item.bottom - container.bottom;
    if (item.top < container.top) strip.current.scrollTop -= container.top - item.top;
  }, [selected]);
  return <nav className="house-switcher" aria-label="Switch between homes"><div className="directory-heading">
    <h2>House numbers</h2><small>{houses.length} homes</small></div>
    <ol ref={strip}>{houses.map(house => {
      const {kind, plate} = houseOutcome(house);
      const number = plateLabel(kind, plate);
      const status = house.savedConfirmation ? 'Verified from a saved record' : outcomeLabels[kind];
      return <li key={house.id}><button type="button" data-kind={kind} data-house={house.id}
        ref={house.id === selected ? current : null} aria-current={house.id === selected ? 'true' : undefined}
        aria-label={[`Home ${house.order}`, number, status].filter(Boolean).join(' · ')}
        title={status} onClick={() => onSelect(house.id)}>
        <small>Home {house.order}</small><strong>{number || '—'}</strong></button></li>;
    })}</ol>
  </nav>;
}

export default function HouseSurveyResults({ run, model, selected, selectedBoundary, merging, active, verifying, busy, starting,
  googleReady, googlePaused, labels, disconnected, showTimeline, storyContext, onControl, onVerify, onRerun, onSelect }) {
  const [outcome, setOutcome] = useState('all');
  const [review, setReview] = useState('');
  const [search, setSearch] = useState('');
  const [showReview, setShowReview] = useState(false);
  const lastSelection = useRef(null);
  const list = useRef(null);
  const listHeading = useRef(null);
  const showList = !selected || merging;
  const counts = countOutcomes(run.houses);
  const visible = filterHouses(run.houses, { outcome, review, search }, labels);
  const filtered = outcome !== 'all' || review !== '' || search.trim() !== '';

  useEffect(() => {
    if (selected) { lastSelection.current = selected; return; }
    if (!lastSelection.current) return;
    const previous = Array.from(list.current?.querySelectorAll('[data-house]') || [])
      .find(button => button.dataset.house === lastSelection.current);
    (previous || listHeading.current)?.focus({ preventScroll: true });
    lastSelection.current = null;
  }, [selected]);

  function clearFilters() {
    setOutcome('all');
    setReview('');
    setSearch('');
  }

  if (!showList && storyContext) {
    const progress = surveyTimeline(run, disconnected);
    return <details className="story-run"><summary>Area progress · {progress.current} · {counts.all} homes</summary>
      {storyContext}
      {run.revisedBoundaryRun && <a href={'?survey=' + run.revisedBoundaryRun}>View reviewed outlines ↗</a>}
      {run.state !== 'outlined' && <RunControls {...{ run, active, verifying, counts, busy, starting, googleReady, googlePaused, onControl, onVerify, onRerun }} />}
      <RunProcess run={run} model={model} showTimeline={Boolean(disconnected)} />
    </details>;
  }

  return <div className="run-results">
    {run.revisedBoundaryRun && <a className="subtle" href={'?survey=' + run.revisedBoundaryRun}>View reviewed outlines for this area ↗</a>}
    {!showList && counts.all > 0 && <HouseSwitcher houses={run.houses} selected={selected} onSelect={onSelect} />}
    {showTimeline && <>
      <SurveyTimeline run={run} disconnected={disconnected} />
      <div className="timeline-controls">
        <RunControls {...{ run, active, verifying, counts, busy, starting, googleReady, googlePaused, onControl, onVerify, onRerun }} />
        <RunProcess run={run} model={model} showTimeline />
      </div>
      {selectedBoundary?.gateBoundary && <BoundaryEvidence item={selectedBoundary} />}
      {selectedBoundary?.issue && <p className="muted">{selectedBoundary.reason || labels[selectedBoundary.issue]}</p>}
    </>}
    {showList && counts.all > 0 && <div className="outcome-totals" role="group" aria-label="Filter by number status">
      {Object.entries(outcomeLabels).filter(([kind]) => !['pending', 'partial'].includes(kind) || counts[kind] || outcome === kind).map(([kind, label]) =>
        <button type="button" key={kind} className={'outcome-total ' + kind} aria-pressed={outcome === kind}
          aria-label={label + ' ' + counts[kind] + ' homes'} onClick={() => setOutcome(kind)}>
          <span>{kind !== 'all' && <i aria-hidden="true" />}{label}</span><strong>{counts[kind]}</strong>
        </button>)}
    </div>}
    {!showTimeline && showList && <>
      <RunControls run={run} active={active} verifying={verifying} counts={counts} busy={busy} starting={starting}
        googleReady={googleReady} googlePaused={googlePaused} onControl={onControl} onVerify={onVerify} onRerun={onRerun} />
      <RunProcess run={run} model={model} />
    </>}
    {showList && (counts.all > 0 || run.evidenceUrl) && <section className="door-directory" aria-label="House numbers">
      <div className="directory-heading"><h2 ref={listHeading} tabIndex={-1}>House numbers</h2>
        {run.evidenceUrl && <a href={run.evidenceUrl} target="_blank" rel="noreferrer">
          <ImagesIcon size={17} aria-hidden="true" />All evidence<ArrowSquareOutIcon size={13} aria-hidden="true" /></a>}
      </div>
      {counts.all > 0 && <>
        <div className="directory-tools">
          <label className="door-search"><MagnifyingGlassIcon size={17} aria-hidden="true" />
            <span className="sr-only">Search by home, number, or reason</span>
            <input type="search" placeholder="Search homes, numbers, or reasons" value={search} onChange={e => setSearch(e.target.value)} />
          </label>
          <button type="button" className="review-filter-toggle" aria-expanded={showReview} aria-controls="house-review-filters"
            data-active={Boolean(review)} onClick={() => setShowReview(!showReview)}><FunnelSimpleIcon size={16} aria-hidden="true" />
            {review === 'reviewed' ? 'Reviewed' : review === 'pending' ? 'Needs review' : 'Filters'}</button>
        </div>
        <div className="review-select" id="house-review-filters" hidden={!showReview}><label>Manual review
          <select aria-label="Review status" value={review} onChange={e => setReview(e.target.value)}>
            <option value="">All review statuses</option><option value="pending">Needs manual review</option><option value="reviewed">Reviewed</option>
          </select></label></div>
        {filtered && <div className="filter-summary"><span role="status">Showing {visible.length} / {counts.all} homes</span>
          <button type="button" onClick={clearFilters}><XIcon size={12} aria-hidden="true" />Clear filters</button></div>}
        {outcome === 'predicted' && visible.length > 0 && <p className="estimate-note">≈ marks a number estimated from neighboring homes and awaiting Street View verification.</p>}
        <ul className="door-list" ref={list}>{visible.map(house =>
          <HouseholdRow key={house.id} house={house} labels={labels} selected={selected} onSelect={onSelect} />)}</ul>
        {!visible.length && <p className="empty muted">No homes match these filters.</p>}
      </>}
    </section>}
    {showList && run.gaps.length > 0 && <section className="gap-list" aria-label="Boundaries to review">
      <h2>Boundaries to review · {run.gaps.length}</h2>{run.gaps.map((gap, index) => <button type="button" key={gap.id}
        aria-pressed={gap.id === selected} onClick={() => onSelect(gap.id)}>{labels[gap.issue]} {index + 1}<CaretRightIcon size={15} aria-hidden="true" /></button>)}
    </section>}
    {showList && run.state === 'completed' && !counts.all && !run.gaps.length &&
      <p className="muted empty">No homes with street frontage were found in this area.</p>}
  </div>;
}
