import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { MagnifyingGlassIcon } from '@phosphor-icons/react/dist/csr/MagnifyingGlass';
import AddressEvidence, { hasFacadePhoto } from './AddressEvidence.jsx';
import InvestigationViews from './InvestigationViews.jsx';
import { publicImageryMessage } from './publicImagery.js';
import { lookupGoogleStreet } from './addressStreetSearch.js';
import { addressQueryReadiness, mapRangeReadiness, requestAddress, surveyTimeout } from './addressApi.js';
import { googleInvestigationSeed, investigateAddress, pauseReason } from './addressInvestigation.js';
import { beginBrowserSurvey, finishBrowserSurvey } from './surveyBrowserWork.js';
import { useSurveyResume } from './useSurveyResume.js';
import { lookupStreetAddress } from './addressLookup.js';
import { doorEstimate, savedDoorViewProof } from './doorSearch.js';
import { checkSuggestedEntrance, corroboratedStreetDoor, readSuggestedEntranceWithVision, walkReferences } from './streetWalk.js';
import { findVerifiedEntrance } from './verifiedEntrances.js';

const PHOTON_API = 'https://photon.komoot.io/api/';
const AREA_ZOOM = { country: 5, state: 8, county: 10, city: 12, district: 13, locality: 14 };
const ADDRESS_INPUT_PAUSE = 900;
const PHOTO_SEARCH_TIMEOUT = 8000;
const ADDRESS_ISSUES = {
  missing_postcode: '请补充五位邮编，例如 70200。',
  ambiguous_house_number: '请确认完整的门牌号。',
  ambiguous_street: '地址里有多个街名，请确认是哪一条。',
  conflicting_postcode: '邮编和小区不一致，请检查邮编。',
  postcode_locality_mismatch: '邮编和城市或州不一致，请检查地址。',
  missing_pilot_area: '请加上小区名或邮编。',
  unknown_street: '请补充完整街名。',
  unsupported_country: '这个本地地址库覆盖马来西亚，请检查国家。',
};

function rangeMessage(range) {
  if (range.rangeRevision && range.totals.mapped + range.totals.estimated) return '点房屋轮廓可查看这一户的门牌和调查证据。';
  if (range.satelliteScan) {
    if (!range.satelliteScan.coverage) return '虚线范围缺少用于分户的高清卫星影像。';
    if (!range.totals.estimated) return '这个范围的卫星图里还没有辨认出独立户位。';
    return '沿房排悬停可查看候选户位，点击可放大。';
  }
  if (range.kind === 'locality') return '红线内显示沿街候选户位。点一排可放大查看，紫色为待分户范围。';
  if (range.reason === 'missing_outlines') return '已匹配道路，这段还缺临街建筑轮廓。';
  if (range.frontageReview) return '每个橘色框是一个估算户位，悬停可逐户查看。紫色范围待分户。';
  const { houseNumber, anchors } = range;
  if (range.reason === 'bracketed') return `实读 ${anchors.join(' 和 ')} 号夹住候选范围。高亮的是推测 ${houseNumber} 号。`;
  if (range.reason === 'observed') return `已标出实读 ${houseNumber} 号及对应轮廓。`;
  if (range.reason === 'uncertain_frontage') return '已标出候选排，分户边界或门牌顺序仍待核对。';
  if (range.reason === 'opposite_parity') return `起点附近实读 ${anchors.join('、')}，已优先框出对面，仍缺同侧邻号。`;
  if (range.reason === 'missing_neighbors') {
    return anchors.length ? `已标出候选排。可见参照 ${anchors.join('、')}，仍缺能夹住目标的同侧实读邻号。`
      : '已标出起点附近的候选排，仍缺同侧实读邻号。';
  }
  return '已画出临街户位。悬停查看户位，点击可放大该排。';
}

function numberClue({ observed, reference, numberRange }) {
  if (observed) return `有 ${observed} 号门牌参照`;
  if (numberRange) return `有 ${numberRange.join('–')} 号的同单双数参照`;
  return reference ? `有 ${reference} 号参照` : '';
}

function addressPlace(candidate) {
  const { street, point: [lng, lat], observed, reference } = candidate;
  return {
    id: street,
    name: street,
    context: numberClue(candidate) || '街道候选',
    coordinate: { lng, lat },
    zoom: observed || reference ? 18.6 : 17.7,
    addressCandidate: true,
  };
}

function findStreetPhotos(street, { houseNumber, postcode }, signal) {
  return requestAddress('photo-search', { street, houseNumber, postcode, indexedOnly: true }, signal);
}

function estimateMessage(result, number) {
  if (result?.conflict) return `已缩小 ${number} 号的搜索范围。地址线索有冲突，门口待核对。`;
  const clue = result?.range ? ` · 依据 ${result.range.join(' 与 ')} 号的位置`
    : result?.provider ? ' · 依据地图地址点' : '';
  if (result?.preferred) return `${number} 号最可能是标出的房屋${clue}。门口待核对。`;
  if (result?.buildings) return `${number} 号有 ${result.buildings} 处候选建筑${clue}。门口待核对。`;
  return `已标出 ${number} 号的候选街段${clue}。门口待核对。`;
}

function photoSearchStatus(result, number) {
  const source = publicImageryMessage(result.publicImagery);
  if (result.status === 'scan_incomplete') return `已检查 ${result.scanned} 张，影像尚未查完。`;
  if (result.stopReason === 'needs_second_view') return '已有实物门牌照片，仍缺对准同一门口的独立视角。';
  if (source && (hasFacadePhoto(result.plate) || result.scanned === 0)) return source;
  if (hasFacadePhoto(result.plate)) return '';
  const observed = result.observed?.length ? ` · 读到 ${result.observed.join('、')} 号` : '';
  const progress = result.scanned ? `已检查 ${result.scanned} 张照片${observed}。` : '';
  if (result.status === 'no_coverage') return '这条街缺少可自动读号的沿街原图。';
  if (result.status === 'ambiguous') return '照片指向多个门口，仍待核对。';
  if (result.status === 'failed' || result.status === 'busy') return '调查暂时无法完成，请重试。';
  return [source, progress, `${number} 号还缺能对上同一门口的照片。`].filter(Boolean).join(' ');
}

function toPlace(feature) {
  const { geometry, properties } = feature;
  if (geometry?.type !== 'Point' || !properties) return null;
  const [lng, lat] = geometry.coordinates;
  if (!Number.isFinite(lng) || !Number.isFinite(lat)) return null;

  const street = [properties.housenumber, properties.street].filter(Boolean).join(' ');
  const name = properties.name || street || properties.city || properties.postcode;
  if (!name) return null;

  const context = [...new Set([street, properties.district, properties.city, properties.state, properties.country])]
    .filter((value) => value && value !== name)
    .join(', ');

  return {
    id: `${properties.osm_type}/${properties.osm_id}`,
    name,
    context,
    country: properties.country,
    coordinate: { lng, lat },
    zoom: AREA_ZOOM[properties.type] ?? 17,
  };
}

export default function PlaceSearch({
  initialQuery = '', proximity, onSelect, onClearAddressResult, onOpenEvidence, onShowRange, onOpenRangeStreet,
  mapSelection, drawing, locked, browsingRecords,
}) {
  const [query, setQuery] = useState(initialQuery);
  const [rangeQuery, setRangeQuery] = useState('');
  const [results, setResults] = useState([]);
  const [message, setMessage] = useState('');
  const [addressScope, setAddressScope] = useState('');
  const [searching, setSearching] = useState(false);
  const [providerUsed, setProviderUsed] = useState(false);
  const [proof, setProof] = useState(null);
  const [checkedViews, setCheckedViews] = useState([]);
  const [rangeStreetPoint, setRangeStreetPoint] = useState(null);
  const request = useRef(null);
  const [pausedSearch, setPausedSearch] = useState(null);
  useSurveyResume(!drawing && !mapSelection && !browsingRecords && pausedSearch?.jobId, jobId => {
    if (request.current === pausedSearch.controller && !request.current.signal.aborted) {
      void choosePlace(pausedSearch.place, pausedSearch.address, { refocus: false, follow: jobId });
    }
  });
  const searchTimer = useRef(null);
  const field = useRef(null);
  const rangeField = useRef(null);

  useEffect(() => () => {
    clearTimeout(searchTimer.current);
    request.current?.abort();
  }, []);

  useLayoutEffect(() => {
    if (!browsingRecords) return;
    clearTimeout(searchTimer.current);
    request.current?.abort();
    setSearching(false);
  }, [browsingRecords]);

  useEffect(() => {
    if (drawing || mapSelection) {
      cancelQueuedSearch();
      request.current?.abort();
      setSearching(false);
      setMessage('');
      setAddressScope('');
      setRangeStreetPoint(null);
    }
  }, [mapSelection, drawing]);

  function cancelQueuedSearch() {
    clearTimeout(searchTimer.current);
  }

  function dismissResults() {
    cancelQueuedSearch();
    request.current?.abort();
    setResults([]);
    setMessage('');
    setAddressScope('');
    setSearching(false);
    setProviderUsed(false);
    setProof(null);
    setCheckedViews([]);
    setRangeStreetPoint(null);
    onClearAddressResult();
  }

  async function choosePlace(place, address = null, { refocus = true, follow } = {}) {
    setPausedSearch(null);
    setResults([]);
    setProviderUsed(false);
    setProof(null);
    setCheckedViews([]);
    if (refocus) field.current?.focus();
    if (!address) {
      onSelect(place);
      setQuery(place.name);
      setMessage('');
      return;
    }

    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    let signal = controller.signal;
    let browserJobId;
    const { scope, candidate: initialCandidate, text } = address;
    const { houseNumber } = scope;
    setAddressScope([scope.postcode, scope.city, scope.locality, initialCandidate?.street].filter(Boolean).join(' → '));
    setMessage(`正在沿街查找 ${houseNumber} 号门口…`);
    setSearching(true);
    const payload = { operation: 'address', address: text, street: initialCandidate?.street, browserFollowup: true };
    function showProgress(message, views) {
      if (signal.aborted) return;
      setMessage(message);
      setCheckedViews(views);
    }
    try {
      let evidence = await investigateAddress(follow ? { operation: 'poll', jobId: follow } : payload, signal, showProgress);
      let seed;
      if (evidence.status === 'needs_seed') {
        seed = await googleInvestigationSeed(text, surveyTimeout(signal, 8000));
        signal.throwIfAborted();
        evidence = await investigateAddress({ ...payload, seed }, signal, showProgress);
      }
      browserJobId = evidence.browserJobId;
      if (signal.aborted) return;
      if (evidence.status === 'paused' && evidence.jobId) setPausedSearch({ controller, address, place, jobId: evidence.jobId });
      setCheckedViews(evidence.checkedViews ?? []);
      if (evidence.status === 'cancelled' || (evidence.status === 'paused' && !evidence.candidate && !initialCandidate)) {
        setMessage(evidence.status === 'cancelled' ? '这项调查已停止。' : pauseReason(evidence.reason));
        return;
      }
      const candidate = initialCandidate ?? evidence.candidate;
      if (!candidate) {
        setMessage('未匹配到可核对的道路。请检查邮编、街名和小区。');
        return;
      }
      const resolvedPlace = place ?? addressPlace(candidate);
      if (evidence.status === 'verified' && evidence.entrance) {
        const point = evidence.entrance;
        const facade = hasFacadePhoto(evidence.facade) ? evidence.facade : null;
        const proof = { point, houseNumber, facade, viewpoint: evidence.viewpoint ?? facade?.viewpoint,
          gateViewpoint: !facade ? evidence.viewpoint : undefined, approachStreet: evidence.approachStreet,
          surveyJob: evidence.surveyProof?.jobId ?? (evidence.observed?.evidence?.length ? evidence.report?.jobId : null),
          photoTarget: !facade && evidence.sourceEngine !== 'google_survey' ? { address: text, street: candidate.street, seed } : null, verified: true };
        setMessage(`${houseNumber} 号 · 已核对门口${facade?.photos.length > 1 ? ' · 双视角门牌证据' : ''}`);
        setProof(proof);
        onSelect({ ...resolvedPlace, coordinate: point, entrance: point, zoom: 19 }, { ...proof, preferStreet: true });
        return;
      }
      if (evidence.sourceEngine === 'google_survey') {
        const row = evidence.observed;
        const usage = evidence.report?.usage;
        const checked = evidence.report?.counts?.read ?? 0;
        const used = usage ? ` · Google ${usage.googleStaticRequests + usage.googlePanoramaRequests} 次 · OpenAI ${usage.openaiAgentRequests + usage.openaiVisionRequests} 次` : '';
        if (evidence.status === 'paused') {
          const reads = (evidence.report?.doors ?? []).filter((d) => !d.rawLiteral && (d.status === 'read' || d.observedLiteral || d.evidence?.length))
            .map((d) => d.observedLiteral ?? d.literal);
          setMessage([pauseReason(evidence.reason), reads.length ? `沿街实读 ${reads.join('、')}。` : '',
            `${houseNumber} 号门口仍待核对。`].join('') + used);
          if (row?.reading) setProof({ houseNumber, viewpoint: row.viewpoint, surveyJob: evidence.report.jobId,
            observedLiteral: row.literal, rawLiteral: row.rawLiteral, verified: false });
          onSelect(resolvedPlace);
        }
        else if (row?.status === 'inferred') {
          const interval = Number.isInteger(row.between) ? `中间有 ${row.between} 户` : '按户位顺序推算';
          setMessage(`推定 ${houseNumber} 号 · 同侧 ${row.neighbors.join(' 和 ')} 号，${interval}。`);
          const gates = evidence.report.doors.filter((door) => door.point && (door === row || row.neighbors.includes(door.number)));
          if (!gates.some((door) => door.number === row.number)) gates.push(row);
          const xs = gates.map((door) => door.point.lng), ys = gates.map((door) => door.point.lat);
          const bounds = [Math.min(...xs), Math.min(...ys), Math.max(...xs), Math.max(...ys)];
          onSelect({ ...resolvedPlace, coordinate: row.point, estimate: { bounds, surveyGates: gates } });
        } else {
          setMessage(row?.rawLiteral ? `格式推定 ${row.literal} · 原读 ${row.rawLiteral}，门口待核对。${used}`
            : row?.status === 'read' ? `实读 ${row.literal} · 入口待独立机位核对。${used}`
            : `沿街实读 ${checked} 户，${houseNumber} 号尚缺两机位同门证据。${used}`);
          if (row?.viewpoint) setProof({ houseNumber, viewpoint: row.viewpoint, surveyJob: evidence.report?.jobId,
            verified: false, observedLiteral: row.literal, rawLiteral: row.rawLiteral });
          onSelect(resolvedPlace);
        }
        return;
      }
      const reviewed = savedDoorViewProof(candidate, houseNumber, { streetReview: evidence.streetReview });
      if (reviewed) {
        const proof = { ...reviewed, photoTarget: { address: text, street: candidate.street, seed } };
        setProof(proof);
        setMessage(`实物门牌 ${reviewed.streetReview.literal} 已在街景核对。门口位置待核对。`);
        onSelect({ ...resolvedPlace, coordinate: reviewed.point, zoom: 19 }, { ...proof, preferStreet: true });
        return;
      }
      const session = await beginBrowserSurvey(signal, text, browserJobId);
      browserJobId = session.jobId;
      signal = session.signal;
      const matches = await lookupStreetAddress(houseNumber, candidate.street, scope, signal).catch(() => []);
      if (signal.aborted) return;
      const reads = [...(evidence.streetObservations ?? [])];
      async function showCorroborated(observations, proofFromFocusedRead) {
        const eligible = evidence.demoStreetVision ? observations.filter(({ reader }) => reader === 'openai') : observations;
        const corroborated = proofFromFocusedRead ?? await corroboratedStreetDoor(candidate, eligible, houseNumber, signal);
        signal.throwIfAborted();
        if (!corroborated) return false;
        const { point, footprint, views } = corroborated;
        const proof = { point, footprint, houseNumber, streetRead: views[0], corroboratingRead: views[1],
          viewpoint: views[0].viewpoint, verified: true, elapsedMs: evidence.elapsedMs, usage: evidence.usage };
        setProof(proof);
        setMessage(`两个街景视角读到 ${views[0].literal}，已对准同一门面。`);
        onSelect({ ...resolvedPlace, coordinate: point, entrance: point, zoom: 19 }, { ...proof, preferStreet: true });
        return true;
      }
      if (await showCorroborated(reads)) return;
      let observation = reads.find(({ number }) => number === houseNumber);
      let streetRead = observation && savedDoorViewProof(candidate, houseNumber, { streetRead: observation });
      function estimateFromReadings() {
        return doorEstimate(candidate, houseNumber, matches, [...(evidence.references ?? []), ...walkReferences(candidate, reads)],
          { ambiguous: evidence.status === 'ambiguous' });
      }
      let estimate = estimateFromReadings();
      let inferred = estimate?.independentRange && estimate.preferred;
      const hasPhoto = hasFacadePhoto(evidence.plate);
      const recordedView = hasPhoto ? evidence.plate.viewpoint : null;
      let suggestedView;
      if (!hasPhoto && !streetRead && evidence.status !== 'ambiguous' && candidate.paths?.length) {
        setMessage(`正在查找 ${houseNumber} 号附近的街景视角…`);
        const lookupSignal = surveyTimeout(signal, 7000);
        const street = await lookupGoogleStreet(candidate, scope, lookupSignal, estimate?.point,
          estimate?.suggestedFrontage).catch(() => null);
        signal.throwIfAborted();
        if (Number.isFinite(street?.viewpoint?.heading)) {
          suggestedView = street.viewpoint.frontageId ? street.viewpoint : { ...street.viewpoint, pitch: -3, zoom: .8 };
        }
      }
      const visionView = suggestedView ?? streetRead?.viewpoint;
      if (visionView && evidence.demoStreetVision && !inferred) {
        setMessage('正在放大门柱，由 OpenAI Vision 盲读…');
        const probeSignal = surveyTimeout(signal, 65_000);
        const focused = await readSuggestedEntranceWithVision(candidate, visionView, houseNumber, probeSignal);
        signal.throwIfAborted();
        setCheckedViews([...(evidence.checkedViews ?? []), ...focused.views]);
        reads.push(...focused.readings);
        if (focused.proof && await showCorroborated([], focused.proof)) return;
        observation = focused.readings.find(({ number }) => number === houseNumber) ?? observation;
        if (observation) streetRead = savedDoorViewProof(candidate, houseNumber, { streetRead: observation });
        estimate = estimateFromReadings();
        inferred = estimate?.independentRange && estimate.preferred;
      } else if (suggestedView && evidence.streetWalk?.views.length && !inferred) {
        setMessage(`正在放大建议视角的门柱并复读…`);
        const probeSignal = surveyTimeout(signal, 17_000);
        const focused = await checkSuggestedEntrance(candidate, suggestedView, houseNumber, probeSignal).catch(() => []);
        signal.throwIfAborted();
        if (await showCorroborated([...reads, ...focused])) return;
        observation = focused[0] ?? observation;
        if (observation) streetRead = savedDoorViewProof(candidate, houseNumber, { streetRead: observation });
      }
      setProviderUsed(Boolean(estimate?.provider));
      const proof = { ...streetRead, point: streetRead?.reviewedTarget?.point ?? (inferred || estimate?.point || resolvedPlace.coordinate), houseNumber, estimated: true,
        facade: evidence.plate,
        streetTargets: streetRead ? undefined : estimate?.streetTargets, bounds: estimate?.bounds,
        viewpoint: recordedView || streetRead?.viewpoint || suggestedView,
        suggestedView: Boolean(suggestedView && !streetRead),
        inferredRange: !streetRead && inferred ? estimate.range : null, walkStopReason: evidence.streetWalk?.stopReason,
        elapsedMs: evidence.elapsedMs, usage: evidence.usage,
        neighborReadings: inferred ? estimate.range.flatMap((value) => reads.find(({ number }) => value === number) ?? []) : [],
        photoTarget: { address: text, street: candidate.street, seed },
        photoStatus: evidence.streetWalk?.views.length ? '' : photoSearchStatus(evidence, houseNumber) };
      setProof(proof);
      setMessage(streetRead ? `街景实读 ${observation.literal} · 入口待核对。`
        : inferred ? `推定 ${houseNumber} 号 · 与同侧 ${estimate.range.join(' 和 ')} 号之间的门面顺序一致。`
        : suggestedView?.frontageId ? '已选出门前建议视角。实物门牌和门口位置待核对。'
        : suggestedView ? `已找到 Google 标注为 ${houseNumber} 号的街景拍摄点。实物门牌和门口位置待核对。`
          : estimateMessage(estimate, houseNumber));
      onSelect(estimate ? { ...resolvedPlace, estimate } : resolvedPlace,
        evidence.status !== 'ambiguous' && proof.viewpoint ? { ...proof, preferStreet: true } : null);
    } catch (error) {
      if (!controller.signal.aborted) {
        const reason = signal.reason ?? error?.message ?? error;
        setMessage(reason === 'global_hold' ? pauseReason(reason) :
          ['user_paused', 'survey_stopped'].includes(reason) ? '这项调查已停止。' : '调查暂时无法完成，请重试。');
      }
    } finally {
      await finishBrowserSurvey(browserJobId, signal.aborted);
      if (!controller.signal.aborted) setSearching(false);
    }
  }

  function openSearchEvidence(result) {
    onOpenEvidence({
      ...result,
      onPhotoViewSaved(viewpoint) {
        setProof((previous) => previous?.photoTarget && previous.photoTarget === result.photoTarget
          && previous.facade?.photoId === result.facade?.photoId
          ? { ...previous, viewpoint: previous.gateViewpoint ?? viewpoint } : previous);
      },
    });
  }

  function showUploadedPlate(target, facade) {
    setProof((previous) => {
      if (!previous || previous.photoTarget !== target) return previous;
      const samePhoto = facade.photoId && facade.photoId === previous.facade?.photoId;
      return { ...previous, facade, viewpoint: previous.gateViewpoint ?? facade.viewpoint ?? (samePhoto ? previous.viewpoint : undefined),
        suggestedView: false, photoStatus: null };
    });
  }

  async function search(value, { automatic = false, rangeOnly = false } = {}) {
    setPausedSearch(null);
    cancelQueuedSearch();
    if (locked) return;
    const text = value.trim();
    if (!text) return;
    const readiness = addressQueryReadiness(text);
    const rangeReadiness = mapRangeReadiness(text);
    if (readiness === 'missing_postcode' || rangeReadiness === 'missing_postcode') {
      dismissResults();
      setMessage(ADDRESS_ISSUES.missing_postcode);
      return;
    }
    if (rangeOnly && rangeReadiness !== 'ready') {
      dismissResults();
      setMessage('请输入小区、街道或完整门牌地址，并加上五位邮编。');
      return;
    }

    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    setResults([]);
    setMessage('');
    setAddressScope('');
    setProviderUsed(false);
    setProof(null);
    setCheckedViews([]);
    setRangeStreetPoint(null);
    setSearching(true);

    try {
      const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(rangeReadiness === 'ready' ? 45000 : 10000)]);
      if (rangeReadiness === 'ready') {
        const frontage = rangeOnly ? 'satellite' : 'investigate';
        let range = await requestAddress('map-range', { address: text, frontage }, signal);
        if (controller.signal.aborted) return;
        if (range.status === 'ready') {
          if (range.kind === 'address' && range.reason !== 'observed') {
            const seed = await googleInvestigationSeed(text, AbortSignal.any([signal, AbortSignal.timeout(3500)])).catch(() => null);
            if (seed && !signal.aborted) range = await requestAddress('map-range', { address: text, seed }, signal);
          }
          if (controller.signal.aborted) return;
          if (onShowRange(range) === false) {
            setMessage('请先完成或退出手动画框。');
            return;
          }
          setAddressScope([range.locality, range.postcode, range.streetLabel ?? range.street].filter(Boolean).join(' · '));
          setMessage(rangeMessage(range));
          setRangeStreetPoint(range.streetPoint ?? null);
          return;
        }
        if (range.status !== 'outside_survey') {
          setMessage(ADDRESS_ISSUES[range.reason] ?? '请核对小区、街名和邮编。');
          return;
        }
        if (rangeOnly) {
          setMessage('画框测试目前覆盖 Taman Desa Temiang, 70200。请检查街名和邮编。');
          return;
        }
      }
      if (readiness === 'ready' || readiness === 'short_address') {
        const match = await requestAddress('investigate', { operation: 'scope', address: text }, signal);
        if (controller.signal.aborted) return;
        if (match.status === 'cancelled') {
          setMessage('这项调查已停止。');
          return;
        }
        if (match.status === 'candidates') {
          const places = match.candidates.map((candidate) => ({
            place: addressPlace(candidate),
            address: { candidate, scope: match, text: match.normalizedInput
              ? `${match.houseNumber} ${candidate.street}, ${match.postcode}, ${match.locality}` : text },
          }));
          if (match.streetSpecified && places.length === 1) {
            await choosePlace(places[0].place, places[0].address, { refocus: !automatic });
          } else {
            setMessage(`正在检查 ${match.locality} 已收录的沿街照片，查找 ${match.houseNumber} 号…`);
            let photos;
            try {
              const photoSignal = AbortSignal.any([controller.signal, AbortSignal.timeout(PHOTO_SEARCH_TIMEOUT)]);
              photos = await findStreetPhotos(null, match, photoSignal);
            } catch {
              // The street picker remains available if there is no local photo service.
            }
            if (controller.signal.aborted) return;
            const photoMatch = ['matched', 'verified'].includes(photos?.status) ? places.find(({ place }) => place.id === photos.street) : null;
            const recorded = places.filter(({ address: { candidate } }) => findVerifiedEntrance(candidate, match.houseNumber));
            const doors = new Set([...recorded, ...(photoMatch ? [photoMatch] : [])]);
            const plausible = new Set([...doors, ...places.filter(({ address }) => address.candidate.observed === match.houseNumber)]);
            if (!match.requireStreetChoice && doors.size === 1 && plausible.size === 1 && photos?.status !== 'ambiguous') {
              const [door] = doors;
              await choosePlace(door.place, door.address, { refocus: !automatic });
              return;
            }
            setResults(places);
            const duplicate = photos?.status === 'ambiguous' || plausible.size > 1;
            const note = duplicate ? `找到多个可能的 ${match.houseNumber} 号门口。` : '';
            setMessage(`${match.postcode} ${match.city} → ${match.locality}。${note}请选择街道查找 ${match.houseNumber} 号。`);
          }
          return;
        }
        if (readiness === 'short_address') {
          setMessage(ADDRESS_ISSUES[match.reason] ?? '请补充完整街名，再查找门牌。');
          return;
        }
        if (match.status === 'outside_survey' || ['unknown_street', 'unrecognized_address_parts', 'conflicting_postcode'].includes(match.reason)) {
          const houseNumber = text.match(/^(?:(?:no\.?|nombor)\s*)?(\d{1,8}[a-z]?)\b/i)?.[1]?.toUpperCase();
          const postcode = text.match(/\b\d{5}\b/)?.[0];
          if (houseNumber && postcode) {
            await choosePlace(null, { scope: { houseNumber, postcode }, text }, { refocus: !automatic });
            return;
          }
        }
        setMessage(ADDRESS_ISSUES[match.reason] ?? '请检查街名、小区和邮编。');
        return;
      }
      const url = new URL(PHOTON_API);
      url.search = new URLSearchParams({ q: text, limit: '5', lat: proximity.lat, lon: proximity.lng });
      const response = await fetch(url, { signal });
      if (!response.ok) throw new Error('Search failed');
      const { features } = await response.json();
      if (controller.signal.aborted) return;
      const places = (features ?? []).map(toPlace).filter(Boolean).map((place) => ({ place }));
      setResults(places);
      if (!places.length) setMessage('没有找到匹配地点。试试加上城市名。');
    } catch {
      if (!controller.signal.aborted) setMessage('搜索暂时不可用，请稍后重试。');
    } finally {
      if (!controller.signal.aborted) setSearching(false);
    }
  }

  function queueAddressSearch(value, { rangeOnly = false } = {}) {
    cancelQueuedSearch();
    const readiness = addressQueryReadiness(value);
    const rangeReadiness = mapRangeReadiness(value);
    if (readiness === 'missing_postcode' || rangeReadiness === 'missing_postcode') {
      setMessage(ADDRESS_ISSUES.missing_postcode);
    } else if (!drawing && (rangeReadiness === 'ready' || (!rangeOnly && readiness === 'ready'))) {
      searchTimer.current = setTimeout(() => void search(value, { automatic: true, rangeOnly }), ADDRESS_INPUT_PAUSE);
    }
  }

  function changeQuery(event, { rangeOnly = false } = {}) {
    const value = event.target.value;
    (rangeOnly ? setRangeQuery : setQuery)(value);
    dismissResults();
    if (!event.nativeEvent.isComposing) queueAddressSearch(value, { rangeOnly });
  }

  return (
    <div className="place-search" onKeyDown={(event) => {
      if (event.key !== 'Escape') return;
      event.preventDefault();
      dismissResults();
      const focusedField = event.target.closest('.range-test-surface') ? rangeField : field;
      focusedField.current?.focus();
    }}>
      <div className="search-surface">
        <h1 className="wordmark">alamat</h1>
        <form className="search-form" role="search" aria-label="搜索地图地点" onSubmit={(event) => {
          event.preventDefault();
          if (!searching) void search(query);
        }}>
          <button type="submit" className="search-submit" aria-label="搜索" disabled={locked || searching || !query.trim()}>
            <MagnifyingGlassIcon size={24} weight="bold" aria-hidden="true" />
          </button>
          <input
            ref={field}
            type="search"
            aria-label="地址或地名"
            placeholder="输入小区、街道或门牌与邮编"
            value={query}
            disabled={locked}
            autoComplete="off"
            maxLength={200}
            onChange={changeQuery}
            onCompositionStart={cancelQueuedSearch}
            onCompositionEnd={(event) => queueAddressSearch(event.currentTarget.value)}
          />
        </form>
      </div>
      <form className="range-test-surface" role="search" aria-label="画框测试" onSubmit={(event) => {
        event.preventDefault();
        if (!searching) void search(rangeQuery, { rangeOnly: true });
      }}>
        <label htmlFor="range-test-address">画框测试</label>
        <div className="search-form range-test-form">
          <input
            ref={rangeField}
            id="range-test-address"
            type="search"
            placeholder="小区、街道或门牌＋邮编"
            value={rangeQuery}
            disabled={locked}
            autoComplete="off"
            maxLength={200}
            onChange={(event) => changeQuery(event, { rangeOnly: true })}
            onCompositionStart={cancelQueuedSearch}
            onCompositionEnd={(event) => queueAddressSearch(event.currentTarget.value, { rangeOnly: true })}
          />
          <button type="submit" className="button button-primary" disabled={locked || searching || !rangeQuery.trim()}>画框</button>
        </div>
      </form>
      {(searching || message) && !results.length
        ? <div className="search-status" role="status">
            {addressScope ? <strong>{addressScope}</strong> : null}
            <p>{[message || '搜索中…', proof?.photoStatus].filter(Boolean).join(' ')}</p>
            {rangeStreetPoint ? <button type="button" className="button compact"
              onClick={() => onOpenRangeStreet(rangeStreetPoint)}>查看起点 360° 街景</button> : null}
            {proof ? <AddressEvidence result={proof} searching={searching} onOpen={openSearchEvidence} onSave={showUploadedPlate} /> : null}
            <InvestigationViews views={checkedViews} stopReason={proof?.walkStopReason} elapsedMs={proof?.elapsedMs} usage={proof?.usage} />
            {providerUsed ? <a className="search-source" href="https://developers.arcgis.com/rest/geocode/" target="_blank" rel="noreferrer">© Esri</a> : null}
          </div> : null}
      {results.length ? (
        <div className="search-results">
          {message ? <p className="search-result-summary" role="status">{message}</p> : null}
          <ul aria-label={results[0].address ? '街道候选' : '地点搜索结果'}>
            {results.map(({ place, address }) => (
              <li key={place.id}>
                <button type="button" onClick={() => choosePlace(place, address)}>
                  <strong>{place.name}</strong>
                  {place.context ? <span>{place.context}</span> : null}
                </button>
                {address?.candidate?.publicSource ? <a className="search-source"
                  href={address.candidate.publicSource.url} target="_blank" rel="noreferrer">
                  {address.candidate.publicSource.title}
                </a> : null}
              </li>
            ))}
          </ul>
          <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noreferrer">© OpenStreetMap contributors</a>
        </div>
      ) : null}
    </div>
  );
}
