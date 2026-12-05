import { useEffect, useMemo, useRef, useState } from 'react';
import { CheckIcon } from '@phosphor-icons/react/dist/csr/Check';
import { PauseIcon } from '@phosphor-icons/react/dist/csr/Pause';
import { PlayIcon } from '@phosphor-icons/react/dist/csr/Play';
import { ArrowClockwiseIcon } from '@phosphor-icons/react/dist/csr/ArrowClockwise';
import { ImagesIcon } from '@phosphor-icons/react/dist/csr/Images';
import HouseSurveyMap from './HouseSurveyMap.jsx';
import SurveyPhotoPreview, { GatePosts, SurveyPhotoViewer } from './SurveyPhotoViewer.jsx';
import { addressDemoMapFeatures, prepareAddressSurveyDemo } from './surveyAddressDemo.js';

const empty = [];

function ReplayPhoto({ photo, onOpen, verified }) {
  const box = photo.box;
  const marker = box?.length === 4 && box.every(Number.isFinite) ? {
    left: box[0] / 10 + '%', top: box[1] / 10 + '%',
    width: (box[2] - box[0]) / 10 + '%', height: (box[3] - box[1]) / 10 + '%',
  } : null;
  return <figure className="address-demo-photo" data-verified={verified}>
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
  const [preview, setPreview] = useState(null);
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
  const showRowNumbers = frame?.showRowNumbers;
  const remaining = Boolean(next);
  const revealArea = frame && frame.stage !== 'locate';
  const features = useMemo(() => demo && frame ? addressDemoMapFeatures(demo, frame) : empty, [demo, frame]);
  const resultPoint = demo?.target.gateBoundary?.mapPoint || demo?.target.anchor;
  const focus = useMemo(() => complete && !showRowNumbers && resultPoint ? { point: resultPoint } : null,
    [complete, showRowNumbers, resultPoint]);
  const photoIndex = preview ? demo?.photos.findIndex(photo => photo.src === preview) ?? -1 : -1;

  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    request('/' + example.runId, undefined, signal).then(run => {
      if (signal.aborted) return;
      const archive = prepareAddressSurveyDemo(example, run);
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
    if (!playing || preview || !frame?.delay || !remaining) return undefined;
    const timer = setTimeout(() => setIndex(current => current === index ? index + 1 : current), frame.delay);
    return () => clearTimeout(timer);
  }, [index, frame, playing, preview, remaining]);

  useEffect(() => {
    if (showEvidence) evidenceHeading.current?.focus({ preventScroll: true });
  }, [showEvidence]);

  function jump(position, fromArchive = false) {
    setPlaying(false);
    setIndex(position);
    if (fromArchive) timeline.current?.scrollIntoView({ block: 'start' });
  }

  function openPhoto(source) {
    setPlaying(false);
    setPreview(source);
  }

  function returnToReplay() {
    setShowEvidence(false);
    requestAnimationFrame(() => evidenceButton.current?.focus({ preventScroll: true }));
  }

  const mapScope = demo ? 'address-replay:' + demo.run.id + ':' + (showRowNumbers ? 'row' : complete ? 'result' : 'area') : null;
  const evidenceTitle = `Evidence for No. ${example.plate}`;
  return <main className="workspace survey-workbench address-demo-workspace">
    <section className="map-card address-demo-map" aria-label="Demo survey map">
      <div className="map-toolbar">
        <strong>{example.street}</strong>
        <button type="button" onClick={onClose}>Exit replay</button>
      </div>
      <HouseSurveyMap mapKey={mapKey} basemap={showRowNumbers ? 'roadmap' : 'hybrid'} onReady={setMapReady}
        activeArea={revealArea ? demo.run.selection : null} fitArea={demo?.run.selection}
        fitPadding={showRowNumbers ? 32 : undefined} fitId={mapScope} focus={focus}
        features={features} vertices={empty} onSelect={id => {
          if (complete && id === demo.target.id) openPhoto(frame.photos.at(-1).src);
        }}>
        {frame && <div className="draw-controls frame-guide">
          <p className="draw-hint">{complete ? 'Located No. ' + example.plate : frame.title}</p>
        </div>}
      </HouseSurveyMap>
      <div className="map-footer">
        {showRowNumbers ? <>
          <span className="map-plate-key"><i aria-hidden="true" />Verified number</span>
          <span className="map-plate-key"><b aria-hidden="true">≈</b>Estimated number</span>
        </> : <span>{complete ? 'The green label marks the verified house number.' : 'The green line marks the survey area. Yellow outlines come from the saved survey.'}</span>}
        {demo && !mapReady && <a href={'/survey-evidence/' + demo.run.id + '/plan.png'} target="_blank" rel="noreferrer">Open the saved survey map ↗</a>}
      </div>
    </section>

    {showEvidence && <aside className="survey-panel address-demo-panel" aria-label={evidenceTitle}>
      <div className="panel-heading">
        <h1 ref={evidenceHeading} tabIndex={-1}>{evidenceTitle}</h1>
        <button type="button" className="subtle" onClick={returnToReplay}>Back to replay</button>
      </div>
      <p className="address-demo-query">{example.address}</p>
      <section className="address-demo-evidence" aria-label="Photos from this search">
        <h2>{demo.photos.length} photos <small>In capture order</small></h2>
        <div className="address-demo-photos two">
          {demo.photos.map(photo => <ReplayPhoto key={photo.src} photo={photo} verified={frame.photos.includes(photo)} onOpen={openPhoto} />)}
        </div>
      </section>
      <a className="address-demo-source" href={demo.target.evidenceUrl} target="_blank" rel="noreferrer">Open the original survey record ↗</a>
    </aside>}
    <aside hidden={showEvidence} className="survey-panel address-demo-panel" aria-label="Survey results">
      <div className="panel-heading">
        <div><p className="address-demo-type">Demo replay</p><h1>AI survey progress</h1></div>
        {complete && <button type="button" className="primary address-demo-evidence-button" ref={evidenceButton}
          onClick={() => setShowEvidence(true)}>
          <ImagesIcon size={18} aria-hidden="true" />View search evidence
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
                {frame.stage === 'outline' && <p className="timeline-count">Homes mapped · {frame.revealed} / {demo.run.houses.length}</p>}
              </div>
              {frame.stage === 'outline' && <progress aria-label="Homes mapped" value={frame.revealed} max={demo.run.houses.length} />}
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
            {demo.frames.map((entry, position) => (entry.stage !== 'outline' || entry.revealed === demo.run.houses.length) && entry.summary &&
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
    {photoIndex >= 0 && <SurveyPhotoViewer photos={demo.photos} index={photoIndex} src={preview}
      onSelect={setPreview} onClose={() => setPreview(null)} />}
  </main>;
}
