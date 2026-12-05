import { useEffect, useId, useRef, useState } from 'react';
import { CaretDownIcon } from '@phosphor-icons/react/dist/csr/CaretDown';
import { CaretLeftIcon } from '@phosphor-icons/react/dist/csr/CaretLeft';
import { CaretRightIcon } from '@phosphor-icons/react/dist/csr/CaretRight';
import { CheckIcon } from '@phosphor-icons/react/dist/csr/Check';
import { MapPinIcon } from '@phosphor-icons/react/dist/csr/MapPin';
import { MagnifyingGlassPlusIcon } from '@phosphor-icons/react/dist/csr/MagnifyingGlassPlus';
import { GatePosts } from './SurveyPhotoViewer.jsx';
import { HouseSwitcher } from './HouseSurveyResults.jsx';
import { houseOutcome, plateLabel } from './surveyHouseOutcomes.js';
import { gatePhotoUrls, photoGatePosts, plateEvidencePhoto } from './surveyHouseEvidence.js';
import { householdTimeline, rememberStoryStep, selectedStoryStep, surveyEntrance } from './surveyHouseholdTimeline.js';

function EvidencePhoto({ src, posts, label, caption, isCrop, google, onOpen }) {
  const [failed, setFailed] = useState(false);
  if (!src) return null;
  if (failed) return <p className="story-note">This photo could not load.<button type="button" className="story-link" onClick={() => setFailed(false)}>Retry</button></p>;
  const center = posts ? Math.min(69, Math.max(31, (posts[0][1] + posts[1][1]) / 20 - 14)) : 50;
  return <figure className="story-photo">
    <button className="story-photo-frame" type="button" aria-label={label} aria-haspopup="dialog"
      data-crop={Boolean(isCrop)} onClick={() => onOpen(src)}>
      <span className="story-photo-plane" style={isCrop ? undefined : { transform: 'translateY(-' + center + '%)' }}>
        <img src={src} alt="" onError={() => setFailed(true)} />
        <GatePosts posts={posts} />
      </span>
      <span className="story-magnify" aria-hidden="true"><MagnifyingGlassPlusIcon size={16} />Enlarge</span>
      {google && <span className="story-credit" aria-hidden="true">Google Street View</span>}
    </button>
    {caption && <figcaption>{caption}</figcaption>}
  </figure>;
}

export default function HouseholdTimeline({ house, run, labels, disconnected, mapReady, mapPeek, onMap, onSelect, onClear, onReturnToStory, onPhoto, pair, heading }) {
  const story = householdTimeline(house, run, labels, disconnected);
  const [choice, setChoice] = useState(() => selectedStoryStep(house.id));
  const [switching, setSwitching] = useState(false);
  const expanded = choice ?? story.preferred;
  const uid = useId();
  const mapButton = useRef(null);
  const resumeButton = useRef(null);
  const wasPeeking = useRef(false);
  useEffect(() => {
    if (mapPeek && window.matchMedia('(max-width: 690px)').matches) {
      wasPeeking.current = true;
      resumeButton.current?.focus({ preventScroll: true });
    } else if (wasPeeking.current) {
      wasPeeking.current = false;
      mapButton.current?.focus({ preventScroll: true });
    }
  }, [mapPeek]);
  const entrance = surveyEntrance(house);
  const geometry = 'mapGeometry' in house ? house.mapGeometry : house.geometry;
  const roofPoint = house.boundaryStatus !== 'gate_only' && geometry ? house.anchor : null;
  const mapPoint = roofPoint || entrance;
  const { kind, plate, reason } = houseOutcome(house);
  const saved = reason === 'saved_confirmation' ? house.savedConfirmation : null;
  const rejected = house.effective?.reviewStatus === 'rejected' || house.reviews?.findLast(r => r.action !== 'located')?.action === 'rejected';
  const reviewedEntrance = house.effective?.entranceStatus === 'verified' && house.reviews?.findLast(review => review.point);
  const reviewedPhoto = reviewedEntrance && house.shots?.find(shot => shot.attempt === reviewedEntrance.attempt)?.photoUrl;
  const gatePhoto = reviewedEntrance ? reviewedPhoto : rejected ? null : gatePhotoUrls(house.gateBoundary)[0] || pair.overview;
  const gatePosts = reviewedEntrance ? null : photoGatePosts(house, gatePhoto);
  const platePhoto = saved ? null : plateEvidencePhoto(house, pair);
  const cue = (house.gateBoundary?.pairingCue || house.gateBoundary?.cue || '').split(/[。；;\n]/u)[0].trim();
  const estimate = kind === 'predicted' ? house.result?.prediction : null;
  const value = plateLabel(kind, plate);
  const street = house.street?.trim();
  const areaStreets = [...new Set(run.houses.map(item => item.street?.trim()).filter(Boolean))];
  const place = street || (areaStreets.length === 1 ? 'Surveyed street · ' + areaStreets[0] : 'Survey area');
  function toggle(step) {
    const next = expanded === step ? 'none' : step;
    setChoice(next);
    rememberStoryStep(house.id, next);
  }
  return <>
    <header className="story-toolbar">
      <span className="story-brand" lang="ms">Alamat</span>
      <button className="story-house-picker" type="button" aria-label={'Switch homes. Current home ' + house.order + ''}
        aria-expanded={switching} aria-controls={uid + '-houses'} onClick={() => { onReturnToStory(); setSwitching(!switching); }}>
        Home {house.order} <CaretDownIcon size={13} aria-hidden="true" /></button>
      <button type="button" className="story-back" onClick={onClear}><CaretLeftIcon weight="bold" size={15} aria-hidden="true" />Back to map</button>
    </header>
    <button type="button" className="story-resume" ref={resumeButton} onClick={onReturnToStory}>
      <CaretLeftIcon size={15} aria-hidden="true" />Back to home {house.order} timeline
    </button>
    <div className="investigation-switcher" id={uid + '-houses'} hidden={!switching}>
      {switching && <HouseSwitcher houses={run.houses} selected={house.id} onSelect={id => { setSwitching(false); onSelect(id); }} />}
    </div>
    <div className="story-intro">
      <p className="story-eyebrow">Survey timeline</p>
      <h2 ref={heading} tabIndex={-1}>How we surveyed this home</h2>
      <p className="story-subtitle">{place} · {run.houses.length} </p>
    </div>
    <ol className="house-story" aria-label={'Home ' + house.order + ' survey timeline'}>
      {['roof', 'gate', 'plate'].map(step => {
        const entry = story[step], open = expanded === step;
        const status = story.activeStep === step ? 'live' : entry.state;
        const waitingForCamera = entry.state === 'waiting' && (step === 'gate' || kind === 'pending');
        const showSummary = !(status === 'live' && waitingForCamera) && (!open || step !== 'gate' || !gatePhoto || !entrance);
        return <li key={step} data-status={status} data-open={open}>
          <span className="story-node" aria-hidden="true">{status === 'done' && <CheckIcon size={17} weight="bold" />}</span>
          <h3><button type="button" className="story-step-toggle" aria-expanded={open} aria-controls={uid + step}
            onClick={() => toggle(step)}>
            <span>{entry.title}</span>
            {step === 'plate' && value && <strong data-kind={kind} className="story-number">{value}</strong>}
            {open ? <CaretDownIcon size={17} aria-hidden="true" /> : <CaretRightIcon size={17} aria-hidden="true" />}
          </button></h3>
          {showSummary && <p className="story-step-summary">{entry.text}</p>}
          {story.activeStep === step && <p className="story-activity" role="status">{story.activity}</p>}
          <div id={uid + step} hidden={!open} className="story-step-body">
            {open && step === 'roof' && mapPoint && <button type="button" className="story-map-link" ref={mapButton}
              disabled={!mapReady} onClick={() => onMap(mapPoint, !roofPoint)}>
              <MapPinIcon size={17} weight="duotone" aria-hidden="true" />{roofPoint ? 'View outline on map' : 'View entrance on map'}</button>}
            {open && step === 'gate' && gatePhoto && <EvidencePhoto key={gatePhoto} src={gatePhoto} posts={gatePosts}
              label={'Enlarge home ' + house.order + ' facade photo'} google={run.source === 'google'} onOpen={onPhoto}
              caption={reviewedEntrance ? 'Original photo used to correct the entrance location.' : cue || (gatePosts ? "The green line connects this home's two gateposts." : entry.text)} />}
            {open && step === 'plate' && <>
              {kind === 'unresolved' && gatePhoto && <button type="button" className="story-link" onClick={() => toggle('gate')}>Check this home's facade</button>}
              {platePhoto && <EvidencePhoto key={platePhoto} src={platePhoto} isCrop
                label={'Enlarge home ' + house.order + ' number evidence'} google={run.source === 'google'}
                onOpen={onPhoto} caption={platePhoto === pair.crop ? 'Enlarged from this home\'s original number photo' : 'Original photo used to read the number'} />}
              {saved?.recordRun && saved.houseId && <a className="story-link" href={'/survey-evidence/' + saved.recordRun + '/houses/' + saved.houseId + '.html'} target="_blank" rel="noreferrer">View number evidence from the saved record ↗</a>}
              {estimate?.anchors?.length > 0 && <p className="story-basis">{estimate.anchors.map(anchor => 'Home ' + anchor.order + ' is No. ' + anchor.plate).join(', ')}
                {Number.isFinite(estimate.step) && '. Along the row, numbers ' + (estimate.step > 0 ? 'increase by ' : 'decrease by ') + Math.abs(estimate.step)}.</p>}
              {kind === 'confirmed' && !saved && house.result?.plate === plate && house.result.inscription && house.result.inscription !== plate &&
                <p className="story-note">Number as written {house.result.inscription}</p>}
            </>}
          </div>
        </li>;
      })}
    </ol>
  </>;
}
