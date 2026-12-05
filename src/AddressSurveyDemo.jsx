import { useEffect, useMemo, useRef, useState } from 'react';
import { CheckIcon } from '@phosphor-icons/react/dist/csr/Check';
import { PauseIcon } from '@phosphor-icons/react/dist/csr/Pause';
import { PlayIcon } from '@phosphor-icons/react/dist/csr/Play';
import { ArrowClockwiseIcon } from '@phosphor-icons/react/dist/csr/ArrowClockwise';
import { ImagesIcon } from '@phosphor-icons/react/dist/csr/Images';
import HouseSurveyMap from './HouseSurveyMap.jsx';
import SurveyPhotoPreview, { GatePosts, SurveyPhotoViewer } from './SurveyPhotoViewer.jsx';
import { addressDemoMapFeatures, prepareAddressSurveyDemo } from './surveyAddressDemo.js';
import { outcomeLabels } from './surveyHouseOutcomes.js';

const empty = [];

function ReplayPhoto({ photo, onOpen }) {
  const box = photo.box;
  const marker = box?.length === 4 && box.every(Number.isFinite) ? {
    left: box[0] / 10 + '%', top: box[1] / 10 + '%',
    width: (box[2] - box[0]) / 10 + '%', height: (box[3] - box[1]) / 10 + '%',
  } : null;
  return <figure className="address-demo-photo">
    <SurveyPhotoPreview src={photo.src} label={'Enlarge ' + photo.title} onOpen={onOpen}>
      <GatePosts posts={photo.posts} />
      {marker && <span className="plate-mark" aria-label="House number location" style={marker} />}
    </SurveyPhotoPreview>
    <figcaption>{photo.title}{photo.caption && <small>{photo.caption}</small>}</figcaption>
  </figure>;
}

export default function AddressSurveyDemo({ example, request, mapKey, onClose }) {
  const [demo, setDemo] = useState(null);
  const [error, setError] = useState('');
  const [reload, setReload] = useState(0);
  const [index, setIndex] = useState(0);
  const [playing, setPlaying] = useState(true);
  const [viewer, setViewer] = useState(null);
  const [mapReady, setMapReady] = useState(false);
  const [showEvidence, setShowEvidence] = useState(false);
  const timeline = useRef(null);
  const evidenceButton = useRef(null);
  const evidenceHeading = useRef(null);
  const frame = demo?.frames[index];
  const previous = demo?.frames[index - 1];
  const next = demo?.frames[index + 1];
  const previousStage = demo?.frames.slice(0, index).findLast(entry => entry.stage !== frame?.stage);
  const nextStage = demo?.frames.slice(index + 1).find(entry => entry.stage !== frame?.stage);
  const complete = frame?.stage === 'complete';
  const showRowNumbers = showEvidence || frame?.showRowNumbers;
  const remaining = Boolean(next);
  const revealArea = frame && frame.stage !== 'locate';
  const features = useMemo(() => demo && frame ? addressDemoMapFeatures(demo, frame, showEvidence) : empty, [demo, frame, showEvidence]);
  const photoIndex = viewer?.photos.findIndex(photo => photo.src === viewer.src) ?? -1;

  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    const loadRun = id => request('/' + id, undefined, signal);
    const followUp = example.followUpRunId ? loadRun(example.followUpRunId).catch(() => null) : null;
    Promise.all([loadRun(example.runId), followUp]).then(([run, followUpRun]) => {
      if (signal.aborted) return;
      const archive = prepareAddressSurveyDemo(example, run, followUpRun);
      for (const photo of archive.photos) {
        const image = new Image();
        image.src = photo.src;
      }
      setDemo(archive);
    }).catch(problem => {
      if (!signal.aborted) setError(problem.message || 'The saved survey could not be loaded.');
    });
    return () => controller.abort();
  }, [example, reload, request]);

  useEffect(() => {
    if (!playing || viewer || !frame?.delay || !remaining) return undefined;
    const timer = setTimeout(() => setIndex(current => current === index ? index + 1 : current), frame.delay);
    return () => clearTimeout(timer);
  }, [index, frame, playing, viewer, remaining]);

  useEffect(() => {
    if (showEvidence) evidenceHeading.current?.focus({ preventScroll: true });
  }, [showEvidence]);

  function jump(position, fromArchive = false) {
    setPlaying(false);
    setIndex(position);
    if (fromArchive) timeline.current?.scrollIntoView({ block: 'start' });
  }

  function openPhoto(src, photos = demo.photos) {
    setPlaying(false);
    setViewer({ src, photos });
  }

  function returnToReplay() {
    setShowEvidence(false);
    requestAnimationFrame(() => evidenceButton.current?.focus({ preventScroll: true }));
  }

  const mapScope = demo ? 'address-replay:' + demo.block.runId + ':' + (showEvidence ? 'block' : showRowNumbers ? 'row' : 'area') : null;
  const counts = demo?.block.counts;
  const blockSummary = showEvidence && [
    `${counts.all} ${counts.all === 1 ? 'home' : 'homes'} surveyed`,
    counts.confirmed > 0 && `${counts.confirmed} verified`,
    counts.predicted > 0 && `${counts.predicted} estimated`,
    counts.partial > 0 && `${counts.partial} partial`,
    counts.unresolved + counts.pending > 0 && `${counts.unresolved + counts.pending} without a number`,
  ].filter(Boolean).join(' · ');
  return <main className="workspace survey-workbench address-demo-workspace" data-evidence={showEvidence}>
    <section className="map-card address-demo-map" aria-label={showEvidence ? 'Survey block map' : 'Demo survey map'}>
      <div className="map-toolbar">
        {showEvidence ? <div className="block-evidence-title">
          <h1 ref={evidenceHeading} tabIndex={-1}>Block evidence</h1>
          <p>{example.street}</p>
        </div> : <strong>{example.street}</strong>}
        <button type="button" onClick={showEvidence ? returnToReplay : onClose}>{showEvidence ? 'Back to replay' : 'Exit replay'}</button>
      </div>
      <HouseSurveyMap mapKey={mapKey} basemap={showRowNumbers && !showEvidence ? 'roadmap' : 'hybrid'} onReady={setMapReady}
        activeArea={revealArea ? demo.block.selection : null} fitArea={demo?.block.selection}
        fitPadding={showEvidence ? 16 : showRowNumbers ? 32 : undefined} fitId={mapScope}
        features={features} vertices={empty} onSelect={id => {
          if (!complete) return;
          if (!showEvidence && id === demo.target.id) {
            openPhoto(frame.photos.at(-1).src);
            return;
          }
          const photo = demo.block.photos.find(item => item.houseId === id);
          if (photo) openPhoto(photo.src, demo.block.photos);
        }}>
        {!showEvidence && frame && <div className="draw-controls frame-guide">
          <p className="draw-hint">{complete ? 'Located No. ' + example.plate : frame.title}</p>
        </div>}
      </HouseSurveyMap>
      <div className="map-footer">
        {showRowNumbers ? <>
          <span className="map-plate-key"><i aria-hidden="true" />Verified number</span>
          {(counts.predicted > 0 || (frame.stage === 'estimate' && demo.estimate)) && <span className="map-plate-key"><b aria-hidden="true">≈</b>Estimated number</span>}
          {counts.partial > 0 && <span className="map-plate-key partial"><b aria-hidden="true">…</b>Partial number</span>}
        </> : <span>The green line marks the survey area. Yellow outlines come from the saved survey.</span>}
        {demo && !mapReady && <a href={'/survey-evidence/' + demo.block.runId + '/plan.png'} target="_blank" rel="noreferrer">Open the saved survey map ↗</a>}
      </div>
    </section>

    {showEvidence && <section className="survey-panel block-evidence" aria-labelledby="block-photo-heading">
      <div className="block-evidence-header">
        <div>
          <h2 id="block-photo-heading">House-number photos</h2>
          <p>{blockSummary}</p>
        </div>
        <div className="block-evidence-links">
          <button type="button" className="subtle" onClick={() => openPhoto(demo.photos[0].src)}>No. {example.plate} search photos</button>
          {demo.block.evidenceUrl && <a href={demo.block.evidenceUrl} target="_blank" rel="noreferrer">
            {demo.block.runId === demo.run.id ? 'Open block report ↗' : 'Open follow-up survey report ↗'}
          </a>}
        </div>
      </div>
      <div className="block-evidence-grid">
        {demo.block.photos.map(photo => <figure className="block-evidence-photo" key={photo.houseId} data-kind={photo.kind}>
          <figcaption><strong>{photo.label}</strong><small>{outcomeLabels[photo.kind]} · Home {photo.order}</small></figcaption>
          <SurveyPhotoPreview src={photo.src} label={`Enlarge ${photo.title}`} onOpen={src => openPhoto(src, demo.block.photos)} />
        </figure>)}
      </div>
    </section>}
    <aside hidden={showEvidence} className="survey-panel address-demo-panel" aria-label="Survey results">
      <div className="panel-heading">
        <div><p className="address-demo-type">Demo replay</p><h1>AI survey progress</h1></div>
        {complete && <button type="button" className="primary address-demo-evidence-button" ref={evidenceButton}
          onClick={() => setShowEvidence(true)}>
          <ImagesIcon size={18} aria-hidden="true" />View block evidence
        </button>}
      </div>
      <p className="address-demo-query">{example.address}</p>
      {!frame && !error && <p className="address-demo-loading" role="status">Loading the saved survey and Street View photos…</p>}
      {error && <div className="address-demo-loading">
        <p role="alert">{error}</p>
        <button type="button" onClick={() => { setError(''); setReload(value => value + 1); }}>Retry</button>
      </div>}
      {frame && <>
        <div className="address-demo-controls" role="group" aria-label="Playback controls">
          {complete ? <button type="button" onClick={() => { setIndex(0); setPlaying(true); }}>
            <ArrowClockwiseIcon size={17} aria-hidden="true" />Replay</button>
            : <button type="button" className="primary" onClick={() => setPlaying(value => !value)}>
              {playing ? <PauseIcon size={16} weight="fill" aria-hidden="true" /> : <PlayIcon size={16} weight="fill" aria-hidden="true" />}
              {playing ? 'Pause' : 'Resume'}</button>}
          <button type="button" disabled={!previous} onClick={() => jump(index - 1)}>Previous step</button>
          <button type="button" disabled={!next} onClick={() => jump(index + 1)}>Next step</button>
          {!complete && <button type="button" className="subtle" onClick={() => jump(demo.frames.length - 1)}>View result</button>}
        </div>
        <ol ref={timeline} className="survey-timeline" aria-label="Survey replay">
          {!complete && previousStage && <li className="timeline-step timeline-previous">
            <span className="timeline-marker" aria-hidden="true"><CheckIcon size={13} weight="bold" /></span>
            <div><strong>Complete</strong><p>{previousStage.summary || previousStage.detail}</p></div>
          </li>}
          <li className="timeline-step timeline-current" data-state={complete ? 'complete' : playing ? 'running' : 'waiting'} aria-current="step">
            <span className="timeline-marker" aria-hidden="true">{complete && <CheckIcon size={13} weight="bold" />}</span>
            <div className="timeline-action" data-estimate={frame.stage === 'estimate'} data-verified={complete}>
              <div role="status" aria-atomic="true">
                {complete ? <div className="address-demo-result">
                  <strong>{example.plate}</strong><h2>{frame.title}</h2>
                </div> : <><strong className="timeline-label">{playing ? 'In progress' : 'Paused'}</strong><h2>{frame.title}</h2></>}
                <p>{frame.detail}</p>
                {complete && demo.target.boundaryStatus === 'gate_only' && <p>The street gate is located. The corner home's roof boundary still needs review.</p>}
                {frame.stage === 'outline' && <p className="timeline-count">Homes mapped · {frame.revealed} / {counts.all}</p>}
              </div>
              {frame.stage === 'outline' && <progress aria-label="Homes mapped" value={frame.revealed} max={counts.all} />}
              {frame.photos && <div className={'address-demo-photos' + (frame.photos.length > 1 ? ' two' : '')}>
                {frame.photos.map(photo => <ReplayPhoto key={photo.src} photo={photo} onOpen={openPhoto} />)}
              </div>}
              {complete && <a className="address-demo-source" href={demo.target.evidenceUrl} target="_blank" rel="noreferrer">Open the original survey record ↗</a>}
            </div>
          </li>
          {nextStage && <li className="timeline-step timeline-next">
            <span className="timeline-marker" aria-hidden="true" />
            <div><strong>Next step</strong><p>{frame.stage === 'estimate' ? 'Verify this house number in the original Street View photo.' : nextStage.title}</p></div>
          </li>}
        </ol>
        {complete && <details className="address-demo-archive">
          <summary>Full walkthrough · {demo.originalCount} original photos</summary>
          <ol className="address-demo-history">
            {demo.frames.map((entry, position) => (entry.stage !== 'outline' || entry.revealed === counts.all) && entry.summary &&
              <li key={position}><button type="button" onClick={() => jump(position, true)}>{entry.title}</button><p>{entry.detail}</p></li>)}
          </ol>
          <h3>Street View photos and close-ups</h3>
          <p>{demo.originalCount} original photos, including inconclusive views</p>
          <div className="address-demo-photos two">
            {demo.photos.map(photo => <ReplayPhoto key={photo.src} photo={photo} onOpen={openPhoto} />)}
          </div>
        </details>}
      </>}
    </aside>
    {photoIndex >= 0 && <SurveyPhotoViewer photos={viewer.photos} index={photoIndex} src={viewer.src}
      onSelect={src => setViewer(current => ({ ...current, src }))} onClose={() => setViewer(null)} />}
  </main>;
}
