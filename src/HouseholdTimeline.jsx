import { ui } from './appLanguage.js';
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
  if (failed) return <p className="story-note">{ui('这张照片暂时无法加载。', 'This photo could not be loaded. ')}<button type="button" className="story-link" onClick={() => setFailed(false)}>{ui('重试', 'Retry')}</button></p>;
  const center = posts ? Math.min(69, Math.max(31, (posts[0][1] + posts[1][1]) / 20 - 14)) : 50;
  return <figure className="story-photo">
    <button className="story-photo-frame" type="button" aria-label={label} aria-haspopup="dialog"
      data-crop={Boolean(isCrop)} onClick={() => onOpen(src)}>
      <span className="story-photo-plane" style={isCrop ? undefined : { transform: 'translateY(-' + center + '%)' }}>
        <img src={src} alt="" onError={() => setFailed(true)} />
        <GatePosts posts={posts} />
      </span>
      <span className="story-magnify" aria-hidden="true"><MagnifyingGlassPlusIcon size={16} />{ui('放大', 'Zoom in')}</span>
      {google && <span className="story-credit" aria-hidden="true">{ui('Google 街景', 'Google Street View')}</span>}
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
  const place = street || (areaStreets.length === 1 ? ui('调查街段 · ', 'Surveyed street · ') + areaStreets[0] : ui('选区调查', 'Selected area survey'));
  function toggle(step) {
    const next = expanded === step ? 'none' : step;
    setChoice(next);
    rememberStoryStep(house.id, next);
  }
  return <>
    <header className="story-toolbar">
      <span className="story-brand" lang="ms">Alamat</span>
      <button className="story-house-picker" type="button" aria-label={ui(`切换住户，当前第 ${house.order} 户`, `Switch home, currently viewing home ${house.order}`)}
        aria-expanded={switching} aria-controls={uid + '-houses'} onClick={() => { onReturnToStory(); setSwitching(!switching); }}>{ui(`第 ${house.order} 户`, `Home ${house.order}`)}<CaretDownIcon size={13} aria-hidden="true" /></button>
      <button type="button" className="story-back" onClick={onClear}><CaretLeftIcon weight="bold" size={15} aria-hidden="true" />{ui('返回地图', 'Back to map')}</button>
    </header>
    <button type="button" className="story-resume" ref={resumeButton} onClick={onReturnToStory}>
      <CaretLeftIcon size={15} aria-hidden="true" />{ui(`返回第 ${house.order} 户时间线`, `Back to the timeline for home ${house.order}`)}</button>
    <div className="investigation-switcher" id={uid + '-houses'} hidden={!switching}>
      {switching && <HouseSwitcher houses={run.houses} selected={house.id} onSelect={id => { setSwitching(false); onSelect(id); }} />}
    </div>
    <div className="story-intro">
      <p className="story-eyebrow">{ui('调查时间线', 'Survey timeline')}</p>
      <h2 ref={heading} tabIndex={-1}>{ui('这一户是怎样查到的', 'How we identified this home')}</h2>
      <p className="story-subtitle">{ui(`${place} · 共 ${run.houses.length} 户`, `${place} · Homes: ${run.houses.length}`)}</p>
    </div>
    <ol className="house-story" aria-label={ui(`第 ${house.order} 户的调查时间线`, `Survey timeline for home ${house.order}`)}>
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
              <MapPinIcon size={17} weight="duotone" aria-hidden="true" />{roofPoint ? ui('在地图上查看户框', 'Show home boundary on map') : ui('在地图上查看入口', 'Show entrance on map')}</button>}
            {open && step === 'gate' && gatePhoto && <EvidencePhoto key={gatePhoto} src={gatePhoto} posts={gatePosts}
              label={ui(`放大第 ${house.order} 户的门面`, `Enlarge the frontage of home ${house.order}`)} google={run.source === 'google'} onOpen={onPhoto}
              caption={reviewedEntrance ? ui('人工校正入口时选用的原图。', 'Original photo used to correct the entrance manually.') : cue ? cue + ui('。', '.') : (gatePosts ? ui('绿线连接这户大门的两根门柱。', 'The green line connects the two gateposts.') : entry.text)} />}
            {open && step === 'plate' && <>
              {kind === 'unresolved' && gatePhoto && <button type="button" className="story-link" onClick={() => toggle('gate')}>{ui('核对这户的门面', 'Check this home’s frontage')}</button>}
              {platePhoto && <EvidencePhoto key={platePhoto} src={platePhoto} isCrop
                label={ui(`放大第 ${house.order} 户的门牌证据`, `Enlarge the house number evidence for home ${house.order}`)} google={run.source === 'google'}
                onOpen={onPhoto} caption={platePhoto === pair.crop ? ui('从本户门牌原图放大', 'Close-up from the original photo of this home’s number') : ui('这次读号对应的原图', 'Original photo for this reading')} />}
              {saved?.recordRun && saved.houseId && <a className="story-link" href={'/survey-evidence/' + saved.recordRun + '/houses/' + saved.houseId + '.html'} target="_blank" rel="noreferrer">{ui('查看已存记录的门牌证据 ↗', 'View saved house number evidence ↗')}</a>}
              {estimate?.anchors?.length > 0 && <p className="story-basis">{estimate.anchors.map(anchor => ui(`第 ${anchor.order} 户为 ${anchor.plate}`, `Home ${anchor.order} has number ${anchor.plate}`)).join(ui('、', ', '))}
                {Number.isFinite(estimate.step) && ui(`，沿街每户${estimate.step > 0 ? '加' : '减'} ${Math.abs(estimate.step)}`, `. Numbers ${estimate.step > 0 ? 'increase' : 'decrease'} by ${Math.abs(estimate.step)} per home`)}{ui('。', '.')}</p>}
              {kind === 'confirmed' && !saved && house.result?.plate === plate && house.result.inscription && house.result.inscription !== plate &&
                <p className="story-note">{ui(`牌面原文 ${house.result.inscription}`, `Text on the plate: ${house.result.inscription}`)}</p>}
            </>}
          </div>
        </li>;
      })}
    </ol>
  </>;
}
