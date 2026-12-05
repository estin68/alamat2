import { useCallback, useEffect, useEffectEvent, useLayoutEffect, useMemo, useRef, useState } from 'react';
import AddressPhotoBatch from './AddressPhotoBatch.jsx';
import PhotoNumberEvidence from './PhotoNumberEvidence.jsx';
import SelectionPhotos from './SelectionPhotos.jsx';
import HouseholdResults, { HouseholdSummary, HouseholdSurveyDetails, RegistryPlateResults, UnlocatedReadings, revealResultRow, useHouseholdReport } from './HouseholdResults.jsx';
import { HOUSE_NUMBER, readHousePhoto, requestAddress } from './addressApi.js';
import AddressEvidence, { hasFacadePhoto } from './AddressEvidence.jsx';
import { googleInvestigationSeed, investigateAddress } from './addressInvestigation.js';
import { lookupAreaAddresses } from './addressLookup.js';
import { bracketedStreetClues, readAreaStreetPlates, streetName } from './addressStreetSearch.js';
import { areaDoorRows, areaEvidenceMessage, currentAreaEntrances, displayedAreaFootprints, householdNumberEvidence, matchAreaEntrances, savedAreaDoorViews, surveyDoorViews, verifiedEntrancesInSelection } from './areaAddressEvidence.js';
import InvestigationViews from './InvestigationViews.jsx';
import { areaBounds, areaFeature, containsPoint, convexAreaCovers } from './area.js';
import { savedDoorViewProof } from './doorSearch.js';
import { orderHouses, matchRowNumbers } from './houseNumbers.js';
import { distanceBetween, projectOnPath } from './lineGeometry.js';
import { distinctEntranceEstimates, estimateStreetEntrances } from './streetEntranceSearch.js';
import { walkAreaViews } from './streetWalk.js';
import { useAreaStreetChecks } from './useAreaStreetChecks.js';
import { useSurveyResume } from './useSurveyResume.js';
import { forgetVerifiedEntrance, saveVerifiedEntrance } from './verifiedEntrances.js';
import {
  SAME_DOOR_METERS, canKeepRowFit, candidateOutlineId, conflictsWithEstablishedFrontage, findEntranceMatch, hasAddressEdits, hasLocatedGate, houseFootprintLayer, housePosition,
  hasNumberEvidence, insideDifferentRoof, isUnmappedManualGate, mappedOutlineFor, matchEditedOutlines, matchesReviewedPositions, primaryRoofForOutline,
  reconcileCandidates, removalForHouse,
} from './houseCandidates.js';

const isCoordinate = (point) => Array.isArray(point) && point.length === 2 && point.every(Number.isFinite);
const validSourceIds = (ids) => ids == null || (Array.isArray(ids) && ids.every((id) => typeof id === 'string'));
const AREA_LOOKUP_DELAY = 200;
const NO_ENTRANCES = [];
const READING_HOUSE_NUMBER = '正在读门牌…';
const HOUSE_STATUS = {
  confirmed: '已确认', inferred: '推算', directory: '地址库 · 待核对', photo: '照片线索 · 待核对',
  unreadable: '未读到', review: '待核对', empty: '未录入',
};

function isFootprint(outline) {
  if (!outline || typeof outline.id !== 'string' || !isCoordinate(outline.anchor) || !validSourceIds(outline.sourceIds)) return false;
  const { type, coordinates } = outline.geometry ?? {};
  const polygons = type === 'Polygon' ? [coordinates] : type === 'MultiPolygon' ? coordinates : null;
  return Array.isArray(polygons) && polygons.length > 0 && polygons.every((polygon) =>
    Array.isArray(polygon) && polygon.length > 0 && polygon.every((ring) =>
      Array.isArray(ring) && ring.length >= 4 && ring.every((point) =>
        Array.isArray(point) && Number.isFinite(point[0]) && Number.isFinite(point[1]))));
}

export default function AddressWorkspace(props) {
  return props.linkedSurvey?.scopeStatus
    ? <ArchivedSelection {...props} /> : <SelectionWorkspace {...props} />;
}

function ArchivedSelection({ area, linkedSurvey, visibleOnMap, map, Marker, onExpand }) {
  const geometry = useMemo(() => areaFeature(area).geometry, [area]);
  const { report, failed, refresh } = useHouseholdReport(geometry, linkedSurvey.street, visibleOnMap, false, linkedSurvey.job);
  return <section className="address-content" aria-label="门牌识别">
    {report && <HouseholdSummary report={report} scope="当前选区" refresh={refresh} />}
    <SelectionPhotos geometry={geometry} preferredJobId={linkedSurvey.job} batchPage={linkedSurvey.batchPage} archiveOnly />
    <HouseholdResults selection report={report} failed={failed} refresh={refresh} map={map} Marker={Marker}
      visible={visibleOnMap} onExpand={onExpand} />
  </section>;
}

function SelectionWorkspace({
  map, Marker, area, mapActions, streetRowRef, visibleOnMap, expanded, onExpand, onStreet, onStreetRowLocated, onFootprints,
  onAddressClue, surveyHeld, linkedSurvey,
}) {
  const [allHouses, setHouses] = useState([]);
  const [location, setLocation] = useState(null);
  const [locationFailure, setLocationFailure] = useState(null);
  const [addressLookup, setAddressLookup] = useState(null);
  const [areaEvidence, setAreaEvidence] = useState(null);
  const [resumedEvidence, setResumedEvidence] = useState(null);
  const [selectionRetry, setSelectionRetry] = useState(null);
  const [areaProgress, setAreaProgress] = useState(null);
  const [acceptedEntrances, setAcceptedEntrances] = useState([]);
  const [detailsOpen, setDetailsOpen] = useState(false);
  const [photoLayer, setPhotoLayer] = useState(null);
  const [selectedId, select] = useState(null);
  const [reviewHouseId, setReviewHouseId] = useState(null);
  const [editTask, setEditTask] = useState(null);
  const [manuallyPlaced, setManuallyPlaced] = useState(false);
  const [rowForm, setRowForm] = useState(false);
  const [rowCount, setRowCount] = useState('');
  const [rowStart, setRowStart] = useState(null);
  const [rowAxis, setRowAxis] = useState(null);
  const [reviewedPositions, setReviewedPositions] = useState(null);
  const [batchReview, setBatchReview] = useState(null);
  const [busy, setBusy] = useState('');
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const pending = useRef(null);
  const entranceSave = useRef(null);
  const establishedRow = useRef(null);
  const removedCandidates = useRef([]);
  const manualRowSelection = useRef(null);
  const activeHouseRow = useRef(null);
  const revealHouseRow = useRef(false);
  const expandWorkspace = useEffectEvent(onExpand);
  const openDoorView = useEffectEvent(onAddressClue);
  const edit = editTask?.area === area ? editTask.mode : null;
  const editing = map && visibleOnMap && expanded ? edit : null;
  const showCandidates = expanded && (detailsOpen || Boolean(editing));
  const selection = useMemo(() => areaFeature(area), [area]);
  const houses = useMemo(() => {
    const previousSelection = location && location.area !== area ? areaFeature(location.area) : null;
    return allHouses.filter((house) => {
      const position = housePosition(house);
      // Wait for reconciliation before revealing automatic pins outside the last result.
      return containsPoint(position, selection)
        && (!previousSelection || hasAddressEdits(house) || containsPoint(position, previousSelection));
    });
  }, [allHouses, area, location, selection]);
  const editedHouses = useMemo(() => houses.filter(hasAddressEdits), [houses]);
  const ownedRoofIds = useMemo(() => new Set(houses.map(mappedOutlineFor)), [houses]);
  const candidateIds = useMemo(() => new Set(location?.candidates.map(({ id }) => id)), [location]);
  const outlineMatches = useMemo(() =>
    matchEditedOutlines(location?.footprints ?? [], candidateIds, editedHouses, undefined, ownedRoofIds),
  [location, candidateIds, editedHouses, ownedRoofIds]);
  const footprintLayer = useMemo(() => houseFootprintLayer(location?.footprints ?? [], houses, outlineMatches, selection, selectedId),
    [houses, location, outlineMatches, selectedId, selection]);
  const overlapping = new Set(houses.map((house) => housePosition(house).join(','))).size !== houses.length;
  const selected = houses.find(({ id }) => id === selectedId);
  const reviewingHouse = Boolean(selected && selectedId === reviewHouseId && edit !== 'row');
  const currentLocation = location?.area === area ? location : null;
  const satellite = currentLocation?.satellite;
  const locationError = locationFailure?.area === area ? locationFailure.message : '';
  const locationChecked = Boolean(currentLocation || locationError);
  const frontageUnavailable = currentLocation?.roadLookupFailed;
  const readingNumber = busy === READING_HOUSE_NUMBER;
  const frontagePath = currentLocation?.frontage?.status === 'matched' ? currentLocation.frontage.path : null;
  const linkedJob = linkedSurvey?.job;
  const evidenceStreet = linkedSurvey?.street ?? currentLocation?.frontage?.name;
  const investigatedEvidence = areaEvidence?.area === area && areaEvidence.street === evidenceStreet
    ? areaEvidence.result : null;
  const following = Boolean(investigatedEvidence && resumedEvidence === investigatedEvidence);
  const retrying = selectionRetry?.area === area && selectionRetry.street === evidenceStreet;
  const checkingSelection = visibleOnMap && locationChecked && (!investigatedEvidence || following || retrying);
  const checkingDoorEvidence = checkingSelection && Boolean(evidenceStreet);
  useSurveyResume(visibleOnMap && !checkingSelection && investigatedEvidence?.status === 'paused' && investigatedEvidence.jobId, () => {
    setAreaProgress(null);
    setResumedEvidence(investigatedEvidence);
  });
  const liveProgress = checkingSelection && areaProgress?.area === area && areaProgress.street === evidenceStreet
    ? areaProgress : null;
  const { report: householdReport, refresh: refreshHouseholds, failed: householdsFailed } = useHouseholdReport(
    selection.geometry, evidenceStreet, visibleOnMap, checkingDoorEvidence, linkedJob);
  const reviewedPlates = householdReport?.reviewedPlates ?? investigatedEvidence?.reviewedPlates ?? NO_ENTRANCES;
  const showPhotoClues = photoLayer?.area === area ? photoLayer.show : reviewedPlates.length === 0;
  const registryEntrances = useMemo(() => verifiedEntrancesInSelection(
    householdReport?.registeredEntrances ?? NO_ENTRANCES, selection), [householdReport, selection]);
  const knownEntrances = liveProgress?.knownEntrances ?? investigatedEvidence?.entrances ?? NO_ENTRANCES;
  const registryIsCurrent = Array.isArray(householdReport?.registeredEntrances) &&
    (liveProgress?.surveyReport?.sourceEngine === 'google_survey' ||
      ['google_survey', 'registry', 'household_inventory'].includes(investigatedEvidence?.sourceEngine));
  const areaEntrances = useMemo(() => currentAreaEntrances(
    knownEntrances, [...registryEntrances, ...acceptedEntrances], evidenceStreet, selection,
    { canonicalStreet: householdReport?.street, registryIsCurrent }),
  [acceptedEntrances, evidenceStreet, householdReport?.street, knownEntrances, registryEntrances, registryIsCurrent, selection]);
  const currentEvidence = useMemo(() => investigatedEvidence && { ...investigatedEvidence, entrances: areaEntrances },
    [areaEntrances, investigatedEvidence]);
  const savedViews = useMemo(() => savedAreaDoorViews(areaEntrances, selection, evidenceStreet),
    [areaEntrances, evidenceStreet, selection]);
  const checkScope = useMemo(() => ({ selection, evidenceStreet, currentEvidence, frontagePath }),
    [selection, evidenceStreet, currentEvidence, frontagePath]);
  const streetReviews = useMemo(() => {
    const batch = currentEvidence?.streetReviews;
    return batch?.entries.flatMap(({ number, review, plate }) => savedDoorViewProof(batch.geometry, number, {
      streetReview: review, facade: hasFacadePhoto(plate) ? plate : null,
    }, selection) ?? []) ?? [];
  }, [currentEvidence?.streetReviews, selection]);
  const evidenceByHouse = useMemo(() => matchAreaEntrances(
    evidenceStreet ? areaEntrances : NO_ENTRANCES, footprintLayer?.features ?? [], frontagePath, houses,
  ), [areaEntrances, evidenceStreet, footprintLayer, frontagePath, houses]);
  const inventoryById = useMemo(() => new Map(householdReport?.households.map((s) => [s.candidateId, s])),
    [householdReport]);
  const ordered = useMemo(() => orderHouses(houses.map((h) =>
    h.streetEntrance ? { ...h, coordinates: housePosition(h) } : h), rowAxis, frontagePath),
    [houses, rowAxis, frontagePath]);
  const conflict = Boolean(householdReport?.counts.conflict);
  const reviewPositions = JSON.stringify(ordered.map(({ id, coordinates }) => [id, coordinates]));
  const currentLookup = addressLookup?.area === area && addressLookup.positions === reviewPositions ? addressLookup : null;
  const addressResults = currentLookup?.result;
  const streetGeometry = currentEvidence?.streetReviews?.geometry;
  const streetClues = useMemo(() => {
    if (!addressResults || !streetGeometry || streetReviews.length < 2) return [];
    const located = new Set(currentEvidence.entrances.map(({ number }) => number));
    return bracketedStreetClues(streetGeometry.paths, streetReviews,
      addressResults.addresses.map(({ number }) => number).filter((number) => !located.has(number)));
  }, [addressResults, currentEvidence, streetGeometry, streetReviews]);
  const plateChecks = useAreaStreetChecks({ scope: checkScope, street: evidenceStreet, targets: streetClues, enabled: visibleOnMap && Boolean(evidenceStreet) && currentEvidence?.sourceEngine !== 'google_survey',
    timeout: 25000, search: (targets, signal) => readAreaStreetPlates(targets, evidenceStreet, signal) });
  const streetProofs = useMemo(() => streetClues.flatMap(({ number }) => {
    const reading = plateChecks.results.get(number);
    return reading ? savedDoorViewProof(streetGeometry, number, { streetRead: reading }, selection) ?? [] : [];
  }), [plateChecks.results, streetClues, streetGeometry, selection]);
  const walkViews = useMemo(() => currentEvidence?.walkGeometry
    ? walkAreaViews(currentEvidence.walkGeometry, currentEvidence.streetObservations, selection, currentEvidence.references)
    : [], [currentEvidence, selection]);
  const surveyReport = liveProgress?.surveyReport ?? currentEvidence?.report;
  const photoReviews = liveProgress?.surveyReport?.photoReviews ?? currentEvidence?.photoReviews;
  const streetViews = useMemo(() => [...streetReviews, ...walkViews, ...streetProofs, ...surveyDoorViews(surveyReport, selection, householdReport)],
    [streetReviews, walkViews, streetProofs, surveyReport, selection, householdReport]);
  const canMatchRowNumbers = Boolean(frontagePath && houses.length >= 2 && !overlapping && houses.every(({ manual }) => !manual));
  const canLookUpNumbers = Boolean((currentLocation || locationError) && (houses.length || footprintLayer)
    && (!evidenceStreet || currentEvidence) && (!houses.length || houses.some(({ id, number }) => !number && !evidenceByHouse.has(id))));
  const entranceViews = useMemo(() => {
    if (!currentEvidence || !frontagePath || (canLookUpNumbers && !currentLookup)) return [];
    const located = new Set(currentEvidence.entrances.map(({ number }) => number));
    for (const house of houses) if (house.streetEntrance) located.add(house.number);
    return streetViews.flatMap((view) => {
      if (view.inferredRange || located.has(view.houseNumber)) return [];
      located.add(view.houseNumber);
      return [{ ...view, number: view.houseNumber }];
    });
  }, [canLookUpNumbers, currentEvidence, currentLookup, frontagePath, houses, streetViews]);
  const entranceChecks = useAreaStreetChecks({ scope: checkScope, street: evidenceStreet, targets: entranceViews, enabled: visibleOnMap && !plateChecks.running && currentEvidence?.sourceEngine !== 'google_survey',
    timeout: 40000, search: (targets, signal) => estimateStreetEntrances(targets, frontagePath, selection, signal) });
  const entranceEstimates = useMemo(() => distinctEntranceEstimates(entranceViews, entranceChecks.results),
    [entranceViews, entranceChecks.results]);
  const reviewed = !overlapping && matchesReviewedPositions(ordered, reviewedPositions);
  const canPlaceRow = !busy && !reviewed && !allHouses.some((h) => h.added || hasNumberEvidence(h) || hasLocatedGate(h));
  const directoryNumbers = useMemo(() => reviewed && canMatchRowNumbers && addressResults
    ? matchRowNumbers(ordered, frontagePath, addressResults.byNumber, addressResults.byHouse) : {},
  [reviewed, canMatchRowNumbers, addressResults, ordered, frontagePath]);
  const numbers = useMemo(() => Object.fromEntries(ordered.flatMap((house) => {
    const slot = inventoryById.get(candidateOutlineId(house));
    return slot?.status === 'inferred' ? [[house.id, slot.number]] : [];
  })), [ordered, inventoryById]);
  const referenceNumbers = Object.values(numbers);
  const needsMoreAddresses = currentLookup && !currentLookup.error && referenceNumbers.some((n) =>
    !addressResults?.byNumber.has(n) && !currentLookup.references.includes(n));
  const confirmedNumbers = useMemo(() => new Set([
    ...houses.flatMap(({ number }) => number ? [number] : []), ...[...evidenceByHouse.values()].map(({ number }) => number),
  ]), [houses, evidenceByHouse]);
  const assignedNumbers = useMemo(() => new Set([...confirmedNumbers, ...Object.values(numbers)]), [confirmedNumbers, numbers]);
  const addressRows = useMemo(() => ordered.map((house, index) => {
    const state = stateOf(house);
    const number = visibleNumber(house, state);
    const nearby = directoryMatch(house);
    const address = addressResults?.byNumber.get(number) ?? (nearby?.number === number ? nearby : undefined);
    return { house, number, address, state, index };
  }), [ordered, numbers, evidenceByHouse, addressResults, directoryNumbers, conflict, inventoryById, assignedNumbers]);
  const { rows, candidates, streetNumbers, viewNumbers, located, covered } = useMemo(() =>
    areaDoorRows(addressRows, [...savedViews, ...streetViews], !evidenceStreet), [addressRows, evidenceStreet, savedViews, streetViews]);
  const savedOutlineViews = useMemo(() => new Map(rows.flatMap(({ view, number }) =>
    view?.verified && view.footprint ? [[`saved:${view.addressId ?? number}`, view]] : [])), [rows]);
  const mapFootprints = useMemo(() => {
    const layer = displayedAreaFootprints(footprintLayer, satellite ? [] : candidates, savedOutlineViews,
      { showCandidates: !satellite && showCandidates, covered });
    if (!satellite?.unresolved.length) return layer;
    const unresolved = satellite.unresolved.map((feature) => ({
      ...feature, properties: { ...feature.properties, houseId: feature.properties.id },
    }));
    return { type: 'FeatureCollection', features: [...(layer?.features ?? []), ...unresolved] };
  }, [footprintLayer, candidates, savedOutlineViews, showCandidates, covered, satellite]);
  const chooseHouse = useCallback((id) => {
    select(id);
    setReviewHouseId((current) => current === id ? current : null);
    setEditTask(null);
    setError('');
    setNotice('');
  }, []);

  useLayoutEffect(() => {
    if (selectedId && !allHouses.some(({ id }) => id === selectedId)) chooseHouse(null);
  }, [allHouses, selectedId, chooseHouse]);

  useLayoutEffect(() => {
    if (!revealHouseRow.current || !expanded || !visibleOnMap) return;
    revealHouseRow.current = false;
    revealResultRow(activeHouseRow.current);
  }, [expanded, reviewingHouse, selectedId, visibleOnMap]);

  useEffect(() => {
    onFootprints?.(visibleOnMap ? mapFootprints : null);
    return () => onFootprints?.(null);
  }, [mapFootprints, onFootprints, visibleOnMap]);

  useLayoutEffect(() => {
    streetRowRef.current = getStreetRow;
    return () => { streetRowRef.current = null; };
  });

  const publishStreetRow = useEffectEvent(() => onStreetRowLocated(area, getStreetRow()));
  useEffect(() => {
    if (currentLocation || allHouses.length) publishStreetRow();
  }, [allHouses, currentLocation, numbers, addressResults, reviewed, rowAxis, evidenceByHouse]);

  function setEdit(mode) {
    setEditTask(mode ? { area, mode } : null);
  }

  function cancelEdit() {
    setEditTask(null);
    setRowStart(null);
    setError('');
    return true;
  }

  async function run(label, task, onError = (problem) => setError(problem.message)) {
    if (pending.current) return;
    const controller = new AbortController();
    pending.current = controller;
    setBusy(label);
    setNotice('');
    setError('');
    try {
      const apply = await task(controller.signal);
      if (!controller.signal.aborted) apply();
    } catch (problem) {
      if (!controller.signal.aborted) onError(problem);
    } finally {
      if (pending.current === controller) {
        pending.current = null;
        setBusy('');
      }
    }
  }

  function findCandidates(forceRefresh = false) {
    run('正在识别建筑轮廓…', async (signal) => {
      const prior = establishedRow.current;
      const nested = prior && convexAreaCovers(prior.area, area);
      const reuseRow = !forceRefresh && nested && !prior.result.satellite && prior.result.candidates.some(({ estimated }) => estimated);
      const response = reuseRow ? prior.result : await requestAddress('candidates', selection, signal);
      const { candidates, frontage } = response;
      if (!Array.isArray(candidates) || candidates.some((candidate) =>
        typeof candidate?.id !== 'string' || !isCoordinate(candidate.coordinates)
        || !validSourceIds(candidate.sourceIds)
        || (candidate.roofAnchor != null && !isCoordinate(candidate.roofAnchor))
        || (candidate.roofRoadPoint != null && !isCoordinate(candidate.roofRoadPoint))
        || (candidate.sourceRoof != null && (!isFootprint(candidate.sourceRoof) || candidate.sourceRoof.id !== candidate.id
          || candidate.sourceRoof.estimated))
        || (candidate.roadPoint != null && !isCoordinate(candidate.roadPoint)))
        || new Set(candidates.map(({ id }) => id)).size !== candidates.length) {
        throw new Error('门牌服务返回了无效的建筑候选。');
      }
      if (frontage?.status === 'matched' && (!Array.isArray(frontage.path)
        || frontage.path.length < 2 || !frontage.path.every(isCoordinate))) {
        throw new Error('门牌服务返回了无效的道路。');
      }
      const fresh = reuseRow ? response : {
        ...response, footprints: Array.isArray(response.footprints) ? response.footprints.filter(isFootprint) : [],
      };
      const roadLookupFailed = reuseRow ? location?.roadLookupFailed : frontage?.status === 'unavailable';
      const preserveFit = !reuseRow && prior && !prior.result.satellite && !fresh.satellite
        && canKeepRowFit(prior.result, fresh, selection, nested);
      const result = preserveFit ? prior.result : fresh;
      return () => {
        const { candidates, frontage, footprintCount, needsCount, estimatedRow, satellite } = result;
        let footprints = result.footprints;
        if (preserveFit) {
          const knownOutlines = new Set(footprints.map(({ id }) => id));
          footprints = [...footprints, ...fresh.footprints.filter(({ id, verificationOnly }) => verificationOnly && !knownOutlines.has(id))];
        }
        const removed = [...removedCandidates.current];
        const inBounds = candidates.filter(({ coordinates }) => containsPoint(coordinates, selection));
        const hasEstimates = inBounds.some(({ estimated }) => estimated);
        const manualSelection = manualRowSelection.current;
        const frontageConflict = prior && result !== prior.result && conflictsWithEstablishedFrontage(prior.result, result, selection, allHouses);
        if (!frontageConflict && result !== prior?.result && inBounds.length && frontage?.status === 'matched') {
          establishedRow.current = { area, result };
        }
        const incomingFrontage = frontage?.status === 'matched' ? frontage.path : null;
        const path = frontageConflict ? null : incomingFrontage;
        const previousSelection = location ? areaFeature(location.area) : selection;
        setHouses((previous) => reconcileCandidates(
          previous, candidates, footprints, selection, removed, manualSelection, undefined, path, { previousSelection, incomingFrontage },
        ));
        setLocation({ area, frontage: frontageConflict ? { status: 'ambiguous' } : frontage,
          rejectedFrontage: frontageConflict ? incomingFrontage : undefined, candidates, footprints, roadLookupFailed, satellite,
          footprintCount: footprintCount ?? candidates.length,
          needsCount: needsCount ?? (inBounds.length === 0), estimatedRow: Boolean(estimatedRow) });
        setLocationFailure(null);
        setAddressLookup(null);
        setRowForm(!hasEstimates && (needsCount || inBounds.length === 0));
      };
    }, (problem) => setLocationFailure({ area, message: problem.message }));
  }

  const syncLocation = useEffectEvent(() => {
    if (!currentLocation) findCandidates();
  });
  useLayoutEffect(() => {
    setBusy('');
    setError('');
    setNotice('');
    return () => {
      pending.current?.abort();
      pending.current = null;
      entranceSave.current?.abort();
      entranceSave.current = null;
    };
  }, [area]);

  useEffect(() => {
    if (!visibleOnMap || readingNumber) return;
    const lookup = setTimeout(() => syncLocation(), AREA_LOOKUP_DELAY);
    return () => clearTimeout(lookup);
  }, [area, visibleOnMap, readingNumber]);

  useEffect(() => {
    if (!checkingSelection) return;
    const controller = new AbortController();
    const signal = controller.signal;
    const payload = { operation: 'area', street: linkedSurvey?.streetLabel ?? evidenceStreet, houseNumber: null, selection };
    function showProgress(message, checkedViews, knownEntrances, _summaries, surveyReport) {
      if (!signal.aborted) setAreaProgress((previous) => ({ area, street: evidenceStreet, message, checkedViews,
        knownEntrances: knownEntrances ?? (previous?.area === area ? previous.knownEntrances : undefined),
        surveyReport: surveyReport ?? (previous?.area === area ? previous.surveyReport : undefined) }));
    }
    async function checkSelection() {
      if (following && !retrying) return investigateAddress({ operation: 'poll', jobId: investigatedEvidence.jobId }, signal, showProgress);
      if (linkedJob && !retrying) return investigateAddress({ operation: 'poll', jobId: linkedJob }, signal, showProgress);
      if (!evidenceStreet) {
        const { records } = await requestAddress('saved', {}, signal);
        return { status: 'no_coverage', scanned: 0, entrances: verifiedEntrancesInSelection(records, selection) };
      }
      if (retrying && selectionRetry.release) {
        const error = await selectionRetry.release;
        signal.throwIfAborted();
        if (error) throw error;
      }
      const result = await investigateAddress(retrying ? { ...payload, retryFrom: selectionRetry.jobId, continueSaved: true } : payload, signal, showProgress);
      if (result.status !== 'needs_seed') return result;
      const [west, south, east, north] = areaBounds(area);
      const center = { lng: (west + east) / 2, lat: (south + north) / 2 };
      const seed = await googleInvestigationSeed(center, signal);
      signal.throwIfAborted();
      if (!seed) return { status: 'outside_survey', entrances: [], scanned: 0 };
      const found = await investigateAddress({ ...payload, seed }, signal, showProgress);
      return found.status === 'needs_seed' ? { ...found, status: 'outside_survey' } : found;
    }
    checkSelection()
      .then((result) => {
        if (!Array.isArray(result.entrances)) throw new Error('Invalid entrance evidence.');
        if (signal.aborted) return;
        setAreaEvidence({ area, street: evidenceStreet, result });
        if (retrying) setSelectionRetry(null);
      }).catch((problem) => {
        if (signal.aborted) return;
        if (retrying) {
          setSelectionRetry(null);
          setError(problem.message || '门牌调查暂时无法开始。');
        } else {
          setAreaEvidence({ area, street: evidenceStreet, result: { error: true, entrances: [] } });
        }
      });
    return () => controller.abort();
  }, [area, checkingSelection, evidenceStreet, following, investigatedEvidence, retrying, selection, selectionRetry, linkedJob, linkedSurvey]);

  useEffect(() => {
    if (!map || !visibleOnMap) return;
    function selectHouse(id) {
      const saved = savedOutlineViews.get(id);
      if (saved) {
        openDoorView({ ...saved, preferStreet: true });
        return;
      }
      if (pending.current || !houses.some((house) => house.id === id)) return;
      if (id === selectedId && expanded) revealResultRow(activeHouseRow.current);
      else revealHouseRow.current = true;
      chooseHouse(id);
      expandWorkspace();
    }

    function pick({ lng, lat }) {
      const coordinates = [lng, lat];
      if (!containsPoint(coordinates, selection)) {
        setError('请在选区内放置标记。');
        return true;
      }
      if (editing === 'move' && selected) {
        const [x, y] = housePosition(selected);
        if (lng === x && lat === y) return cancelEdit();
      }
      if (editing !== 'row' && houses.some((house) => {
        const [x, y] = housePosition(house);
        return (editing !== 'move' || house.id !== selectedId) && lng === x && lat === y;
      })) {
        setError('这个位置已有户位，请选另一个门口。');
        return true;
      }
      if (editing === 'row') {
        if (!rowStart) {
          setRowStart(coordinates);
          setError('');
          return true;
        }
        if (Math.hypot(lng - rowStart[0], lat - rowStart[1]) < .000008) {
          setError('请点选同一排另一端的门口。');
          return true;
        }
        const count = Number(rowCount);
        const row = Array.from({ length: count }, (_, index) => ({
          id: `row-${index + 1}`,
          coordinates: rowStart.map((start, axis) => start + (coordinates[axis] - start) * index / (count - 1)),
          manual: true,
        }));
        if (row.some((house) => !containsPoint(house.coordinates, selection))) {
          setError('首尾门口之间有位置落在选区外。请重新点选同一排的门口。');
          return true;
        }
        setHouses(row);
        manualRowSelection.current = selection;
        setRowAxis([rowStart, coordinates]);
        setRowStart(null);
        setRowForm(false);
        select(null);
      } else if (editing === 'add') {
        const id = `manual-${crypto.randomUUID()}`;
        setHouses((previous) => [...previous, { id, coordinates, manual: true, added: true }]);
        select(id);
      } else {
        forgetVerifiedEntrance(selected?.streetEntrance?.recordKey);
        setHouses((previous) => previous.map((house) => house.id === selectedId ? {
          ...house, coordinates, manual: true, streetEntrance: undefined, gateLocated: undefined, gateFrontagePath: undefined,
          mappedOutlineId: mappedOutlineFor(house),
          number: house.streetEntrance ? undefined : house.number,
        } : house));
      }
      if (editing !== 'row') setManuallyPlaced(true);
      setReviewedPositions(null);
      setEditTask(null);
      setError('');
      return true;
    }
    function describeHouse(id) {
      const saved = savedOutlineViews.get(id);
      if (saved) return [`${saved.houseNumber} 号`, saved.approachStreet].filter(Boolean).join(' · ');
      const house = houses.find((candidate) => candidate.id === id);
      if (!house) return '';
      const number = visibleNumber(house);
      return [number ? `${number} 号` : '门牌待定位', evidenceStreet].filter(Boolean).join(' · ');
    }
    mapActions.current = editing ? { pick, cancel: cancelEdit } : { selectHouse, describeHouse };
    return () => { mapActions.current = null; };
  }, [chooseHouse, editing, expanded, houses, map, mapActions, rowCount, rowStart, savedOutlineViews, selected, selectedId, selection, visibleOnMap, numbers, evidenceByHouse, evidenceStreet, addressResults]);

  useEffect(() => {
    if (!map || !Marker || editing !== 'row' || !rowStart) return;
    const element = document.createElement('span');
    element.className = 'address-marker';
    element.textContent = '起点';
    const marker = new Marker({ element }).setLngLat(rowStart).addTo(map);
    return () => marker.remove();
  }, [editing, map, Marker, rowStart]);

  function directoryMatch(house) {
    const address = addressResults?.byHouse.get(house.id) ?? addressResults?.byNumber.get(directoryNumbers[house.id]);
    return address && !assignedNumbers.has(address.number) ? address : undefined;
  }

  function locatedNumber(house) {
    return householdNumberEvidence(house, inventoryById.get(candidateOutlineId(house)), evidenceByHouse.get(house.id));
  }

  function stateOf(house) {
    const evidence = locatedNumber(house);
    if (evidence) return evidence.state;
    if (house.number) return 'review';
    if (house.photoNumber || house.photoCandidates?.length) return 'photo';
    if (house.entry) return 'review';
    if (numbers[house.id]) return 'inferred';
    if (directoryMatch(house)) return 'directory';
    if (house.photoNumber === null) return 'unreadable';
    return 'empty';
  }

  function visibleNumber(house, state = stateOf(house)) {
    const evidence = locatedNumber(house);
    if (evidence) return evidence.number;
    if (state === 'directory') return directoryMatch(house)?.number;
    return house.number || evidenceByHouse.get(house.id)?.number || house.photoNumber;
  }

  function statusLabel(house) {
    const state = stateOf(house);
    return state === 'confirmed' && house.streetEntrance ? '街景已核对'
      : state === 'confirmed' && evidenceByHouse.has(house.id) ? '门口证据已核对' : HOUSE_STATUS[state];
  }

  function entranceFrontage(house) {
    if (house.gateFrontagePath) return house.gateFrontagePath;
    if (frontagePath) return frontagePath;
    const established = establishedRow.current?.result;
    if (established?.frontage?.status !== 'matched') return null;
    const roofId = mappedOutlineFor(house);
    const known = established.candidates.find((candidate) =>
      candidate.id === house.id || (roofId && primaryRoofForOutline(candidate) === roofId));
    const point = house.roofRoadPoint ?? known?.roadPoint;
    return point && projectOnPath(point, established.frontage.path)?.distance <= 2 ? established.frontage.path : null;
  }

  async function verifyStreetEntrance(id, number, coordinates, viewpoint) {
    const house = houses.find((candidate) => candidate.id === id);
    if (!house || pending.current || entranceSave.current) return '当前户位无法核对，请重新选择。';
    if (!HOUSE_NUMBER.test(number)) return '请输入街景里看清的实物门牌。';
    const existing = evidenceByHouse.get(id);
    const expected = house.number ?? existing?.number;
    if (expected && number !== expected) return `读到的是 ${number}，当前选中的是 ${expected}。请核对住户。`;
    if (!isCoordinate(coordinates) || !containsPoint(coordinates, selection)) return '请在选区内点选实际门口。';
    const footprints = currentLocation?.footprints ?? [];
    const candidates = currentLocation?.candidates ?? [];
    const neighbors = allHouses.filter((other) => other.id !== id);
    const competing = neighbors.filter(hasAddressEdits);
    const savedRoof = mappedOutlineFor(house);
    const verifiedGate = hasLocatedGate(house) || existing?.source === 'verified';
    const previousGate = house.streetEntrance?.coordinates ?? existing?.point ?? housePosition(house);
    const moved = previousGate.some((value, axis) => value !== coordinates[axis]);
    const withinSavedRoof = existing?.footprint && containsPoint(coordinates, { geometry: existing.footprint });
    if (verifiedGate && moved) {
      const neighborRoof = areaEntrances.some((entry) => entry.number !== number && entry.footprint
        && containsPoint(coordinates, { geometry: entry.footprint }));
      if (neighborRoof || (!withinSavedRoof && insideDifferentRoof(coordinates, house, allHouses, footprints, candidates))) {
        return '这个门口已有户位，请在地图上核对两户的位置。';
      }
    }
    const houseFrontage = entranceFrontage(house);
    const knownPlacement = (verifiedGate && !moved) || withinSavedRoof;
    const match = knownPlacement ? undefined
      : findEntranceMatch(footprints, candidates, house, houseFrontage, coordinates, verifiedGate ? neighbors : competing);
    if (match === null || (!knownPlacement && !match
      && matchEditedOutlines(footprints, candidateIds, [house], undefined, ownedRoofIds).claimed.has(id))) {
      return '这个位置无法对应到一户，请在地图上重新点选门口。';
    }
    const target = match?.outline;
    const changes = { coordinates, number, entry: undefined, gateLocated: true, streetEntrance: { coordinates, viewpoint },
      gateFrontagePath: match ? match.frontagePath : houseFrontage };
    const targetRoof = target && primaryRoofForOutline(target);
    const sharesEstimate = target?.estimated && savedRoof && savedRoof !== targetRoof && target.sourceIds?.includes(savedRoof);
    const independentPin = target && house.added && !savedRoof
      && houses.some((other) => other.id !== id && candidateOutlineId(other) === target.id);
    const assignsOutline = !verifiedGate && target && (!target.estimated || candidateIds.has(target.id)) && footprints.includes(target)
      && !sharesEstimate && !independentPin;
    const placement = assignsOutline ? { houseId: id, outlineId: target.id } : undefined;
    const roofTaken = !verifiedGate && targetRoof && competing.some((other) =>
      mappedOutlineFor(other) === targetRoof || other.sourceIds?.includes(targetRoof));
    const independentGate = !assignsOutline && (independentPin || isUnmappedManualGate(house));
    const sameDoor = (independentGate ? allHouses : competing).some((other) =>
      other.id !== id && distanceBetween(housePosition(other), coordinates) <= SAME_DOOR_METERS);
    // A source-less estimate can cover two independently verified gates.
    const blockingOccupants = targetRoof ? competing : competing.filter((other) => !hasLocatedGate(other));
    const occupiedTarget = assignsOutline
      && matchEditedOutlines(
        footprints, new Set([...candidateIds, target.id]), blockingOccupants, undefined, ownedRoofIds,
      ).occupiedOutlines.has(target.id);
    if (sameDoor || roofTaken || occupiedTarget) {
      return '这个门口已有户位，请在地图上核对两户的位置。';
    }
    const removed = [...removedCandidates.current];
    const manualSelection = manualRowSelection.current;
    function applyVerification(previous) {
      const verified = previous.map((candidate) => candidate.id === id ? { ...candidate, ...changes } : candidate);
      const next = currentLocation
        ? reconcileCandidates(
          verified, currentLocation.candidates, currentLocation.footprints, selection, removed, manualSelection, placement, frontagePath,
          { incomingFrontage: currentLocation.rejectedFrontage ?? frontagePath },
        )
        : verified;
      const applied = next.find((candidate) => candidate.id === id);
      if (!applied || (placement && candidateOutlineId(applied) !== placement.outlineId)
        || next.some((other) => other.id !== id && housePosition(other).every((value, axis) => value === changes.coordinates[axis]))) {
        return null;
      }
      return next;
    }
    const verified = applyVerification(allHouses);
    if (!verified) return '这个门口已有户位，请在地图上核对两户的位置。';
    const road = [currentLocation?.frontage, establishedRow.current?.result?.frontage]
      .find((frontage) => frontage?.status === 'matched' && frontage.path === changes.gateFrontagePath);
    const street = road?.name ?? house.streetEntrance?.street;
    let registered = false;
    if (street) {
      const controller = new AbortController();
      entranceSave.current = controller;
      try {
        const [lng, lat] = coordinates;
        const reviewedHouse = verified.find((candidate) => candidate.id === id);
        const roofId = mappedOutlineFor(reviewedHouse);
        const roof = [reviewedHouse.mappedRoof, reviewedHouse.sourceRoof, target, ...footprints]
          .find((outline) => outline && !outline.estimated && outline.id === roofId);
        const streetEntry = evidenceStreet && streetName(street) === streetName(evidenceStreet)
          ? areaEntrances.find((entry) => entry.number === number && entry.source === 'verified') : null;
        const footprint = existing?.footprint ?? house.streetEntrance?.record?.footprint ?? streetEntry?.footprint ?? roof?.geometry;
        const result = await requestAddress('verify-entrance', {
          street, houseNumber: number, entrance: { lng, lat }, viewpoint,
          addressId: house.streetEntrance?.addressId ?? existing?.addressId,
          footprint,
        }, AbortSignal.any([controller.signal, AbortSignal.timeout(8000)]));
        if (controller.signal.aborted) return '选区已更新，请重新选择住户。';
        if (result.status === 'saved' && result.addressId) {
          registered = true;
          const gate = [result.entrance.lng, result.entrance.lat];
          changes.coordinates = gate;
          changes.streetEntrance.coordinates = gate;
          changes.streetEntrance.addressId = result.addressId;
          const record = { number, street, point: gate, source: 'verified', addressId: result.addressId,
            footprint: result.footprint, facade: result.facade, viewpoint: result.viewpoint,
            approachStreet: result.approachStreet ?? street };
          changes.streetEntrance.record = record;
          setAcceptedEntrances((accepted) => [...accepted.filter((entry) => entry.addressId !== record.addressId), record]);
        } else if (result.status !== 'outside_survey') {
          return '正式地址库没有确认保存，请重试。';
        }
      } catch (error) {
        return `保存门口失败。${error.message}`;
      } finally {
        if (entranceSave.current === controller) entranceSave.current = null;
      }
      changes.streetEntrance.street = street;
      changes.streetEntrance.recordKey = saveVerifiedEntrance(
        { street, number, coordinates: changes.coordinates, viewpoint }, house.streetEntrance?.recordKey,
      );
    }
    setHouses((previous) => previous === allHouses && changes.coordinates === coordinates ? verified : applyVerification(previous) ?? previous);
    setError('');
    setNotice(registered ? `${number} 号已存入正式地址库。下次搜索同一地址可直接定位门口。`
      : `${number} 号已在地图核对。正式地址库目前收录试点街道。`);
    return '';
  }

  function getStreetRow(id = selected?.id) {
    return {
      id, frontagePath, onSelect: chooseHouse, onVerifyEntrance: verifyStreetEntrance,
      footprints: footprintLayer?.features.filter(({ properties }) => properties.linked) ?? [],
      houses: ordered.map((house, index) => {
        const { id: houseId, streetEntrance } = house;
        const evidence = evidenceByHouse.get(houseId);
        const coordinates = streetEntrance?.coordinates ?? evidence?.point ?? house.coordinates;
        const savedViewpoint = evidence?.viewpoint ?? evidence?.facade?.viewpoint;
        const number = visibleNumber(house);
        const state = stateOf(house);
        const path = entranceFrontage(house);
        const nearest = path ? projectOnPath(coordinates, path) : null;
        return {
          id: houseId, coordinates, frontagePath: path, roadPoint: nearest?.distance <= 35 ? nearest.coordinates : null,
          badge: number || String(index + 1), label: number ? `${number} 号` : `第 ${index + 1} 户`,
          state, statusLabel: statusLabel(house),
          streetEntrance: streetEntrance ?? (evidence ? { coordinates, viewpoint: savedViewpoint } : undefined),
        };
      }),
    };
  }

  useEffect(() => {
    if (!map || !Marker || !visibleOnMap) return;
    const markers = (showCandidates ? addressRows : rows).flatMap(({ house, number: label, state, index }) => {
      if (!house || covered.has(house.id) || (!showCandidates && inventoryById.has(candidateOutlineId(house)))) return [];
      const number = viewNumbers.has(label) ? null : label;
      if (!number && !showCandidates) return [];
      const entrance = house.streetEntrance?.coordinates ?? evidenceByHouse.get(house.id)?.point;
      const position = entrance ?? house.coordinates;
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'address-marker';
      button.dataset.state = state;
      if (entrance) button.dataset.entrance = 'true';
      button.setAttribute('aria-label', `第 ${index + 1} 户${number ? ` · ${number}` : ''}`);
      button.title = [statusLabel(house), evidenceStreet && `门前道路 · ${evidenceStreet}`].filter(Boolean).join(' · ');
      button.setAttribute('aria-pressed', String(house.id === selectedId));
      button.textContent = number || '•';
      button.addEventListener('click', (event) => {
        event.stopPropagation();
        if (pending.current) return;
        if (editing) {
          const [lng, lat] = position;
          mapActions.current?.pick?.({ lng, lat });
          return;
        }
        mapActions.current?.selectHouse?.(house.id);
      });
      return [new Marker({ element: button, anchor: entrance ? 'top' : 'center' }).setLngLat(position).addTo(map)];
    });
    return () => markers.forEach((marker) => marker.remove());
  }, [map, Marker, addressRows, rows, viewNumbers, selectedId, editing, mapActions, visibleOnMap, evidenceByHouse, evidenceStreet, showCandidates, covered, inventoryById]);

  useEffect(() => {
    if (!map || !Marker || !visibleOnMap || editing || !viewNumbers.size) return;
    const markers = rows.flatMap(({ view, number }) => {
      if (!view || (!showPhotoClues && view.displayPoint && !view.verified)) return [];
      const estimate = view.verified ? undefined : entranceEstimates.get(number);
      const point = view.verified ? view.point : view.displayPoint ?? view.inferredPoint ?? estimate?.point;
      if (!point) return [];
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'address-marker';
      button.dataset.state = view.verified ? 'confirmed' : view.displayPoint ? 'plate-read' : view.inferredRange ? 'inferred' : 'entrance-estimate';
      if (view.verified) button.dataset.entrance = 'true';
      const literal = view.observedLiteral ?? number;
      button.textContent = view.verified ? literal : view.inferredRange ? `推测 ${literal}` : `线索 ${literal}`;
      button.setAttribute('aria-label', `${view.observedLiteral ?? number} · ${view.verified ? '已存门口'
        : view.rawLiteral ? '门牌格式推定，待核对' : view.displayPoint ? '照片线索，住户待核对'
          : view.inferredRange ? '按同侧邻号推定' : '街景估算入口'}`);
      button.title = view.verified ? '入口已核对 · 点开街景' : view.rawLiteral ? '门牌格式推定 · 点开街景'
        : view.displayPoint ? '照片线索 · 点开街景核对住户' : view.inferredRange
        ? `推定：同侧 ${view.inferredRange.join(' 和 ')} 号之间` : '多视角估算入口 · 点开街景核对';
      button.addEventListener('click', (event) => {
        event.stopPropagation();
        openDoorView({ ...view, entranceEstimate: estimate, preferStreet: true });
      });
      if (view.verified) return [new Marker({ element: button, anchor: 'top' }).setLngLat(point).addTo(map)];
      if (view.displayPoint) return [new Marker({ element: button, anchor: 'center' }).setLngLat(point).addTo(map)];
      const element = document.createElement('span');
      element.className = 'address-entrance-pin';
      element.append(button);
      return [new Marker({ element, anchor: 'bottom' }).setLngLat(point).addTo(map)];
    });
    return () => markers.forEach((marker) => marker.remove());
  }, [editing, entranceEstimates, rows, map, Marker, showPhotoClues, viewNumbers, visibleOnMap]);

  function update(id, changes) {
    if (Object.hasOwn(changes, 'streetEntrance') && !changes.streetEntrance) {
      forgetVerifiedEntrance(allHouses.find((house) => house.id === id)?.streetEntrance?.recordKey);
    }
    setHouses((previous) => previous.map((house) => house.id === id ? { ...house, ...changes } : house));
  }

  function savePhoto(id, { number, candidates }, photoName) {
    update(id, { photoNumber: number, photoCandidates: candidates, photoName });
  }

  function readPhoto(event) {
    const [file] = event.target.files;
    event.target.value = '';
    if (!file || !selected) return;
    const id = selected.id;
    run(READING_HOUSE_NUMBER, async (signal) => {
      const reading = await readHousePhoto(file, signal);
      return () => {
        savePhoto(id, reading, file.name);
        setNotice(reading.candidates.length
          ? '请查看号码线索，核对照片里的门口和户位。'
          : reading.number ? '请对照照片确认读到的号码。' : '未找到可读的号码线索。可以换一张近一点的照片。');
      };
    });
  }

  function confirmNumber(event) {
    event.preventDefault();
    const number = selectedDraft.trim().toUpperCase();
    if (!HOUSE_NUMBER.test(number)) {
      setError('请输入门牌，例如 36 或 34A。');
      return;
    }
    update(selected.id, {
      number, entry: undefined, gateLocated: hasLocatedGate(selected) || undefined,
      streetEntrance: number === selected.number ? selected.streetEntrance : undefined,
    });
    setError('');
    setNotice('');
  }

  function findDoorNumbers() {
    const outlines = currentLocation ? footprintLayer?.features ?? [] : [];
    const linked = outlines.filter(({ properties }) => properties.linked);
    const anchorsByHouse = new Map(linked.map(({ properties }) => [properties.houseId, properties.anchor]));
    const footprints = linked.map(({ geometry, properties }) => ({
      id: properties.houseId, geometry, anchor: properties.anchor, estimated: properties.estimated,
    }));
    const eligible = new Set(ordered.map(({ id }) => id));
    const outsideHouses = allHouses.filter((house) => !eligible.has(house.id) && hasLocatedGate(house));
    const outsideRoofIds = new Set(outsideHouses.flatMap((house) =>
      [mappedOutlineFor(house), ...(house.sourceIds ?? [])]).filter(Boolean));
    const outsideEstimates = outsideHouses.flatMap(({ number, estimate }) =>
      number && estimate ? [{ ...estimate, number }] : []);
    const outsideRoofs = new Map();
    const neighborAnchors = new Map(footprints.map(({ id, anchor }) => [id, anchor]));
    const measuredAnchors = new Map(footprints.filter(({ estimated }) => !estimated).map(({ id, anchor }) => [id, anchor]));
    const linkedRoofIds = new Set(linked.filter(({ properties }) => !properties.estimated).map(({ id }) => id));
    for (const house of allHouses) {
      const roof = house.mappedRoof ?? house.sourceRoof;
      if (!roof || roof.id !== mappedOutlineFor(house)) continue;
      const anchor = house.roofAnchor ?? roof.anchor;
      linkedRoofIds.add(roof.id);
      neighborAnchors.set(house.id, anchor);
      if (outsideRoofIds.has(roof.id)) outsideRoofs.set(roof.id, roof);
      if (!eligible.has(house.id)) continue;
      if (!measuredAnchors.has(house.id)) footprints.push({ id: house.id, geometry: roof.geometry, anchor });
      measuredAnchors.set(house.id, anchor);
    }
    // A reused row fit can retain measured roofs even when their houses leave the crop.
    const measuredRoofs = [
      ...(currentLocation?.footprints ?? []).filter(({ estimated }) => !estimated),
      ...(currentLocation?.candidates ?? []).flatMap(({ sourceRoof }) => sourceRoof ? [sourceRoof] : []),
    ];
    for (const roof of measuredRoofs) {
      if (!linkedRoofIds.has(roof.id)) neighborAnchors.set(roof.id, roof.anchor);
      if (outsideRoofIds.has(roof.id)) outsideRoofs.set(roof.id, roof);
    }
    const positions = ordered.map((house) => measuredAnchors.get(house.id) ?? anchorsByHouse.get(house.id) ?? housePosition(house));
    for (const { id, properties } of outlines) {
      if (!properties.linked && !outsideRoofIds.has(id)) positions.push(properties.anchor);
    }
    if (!positions.length) return;
    const lookup = { area, positions: reviewPositions, references: referenceNumbers };
    run('正在匹配门牌…', async (signal) => {
      try {
        const result = await lookupAreaAddresses({
          positions, footprints, neighborAnchors, excludedAddresses: [...outsideRoofs.values(), ...outsideEstimates],
          selection, bounds: areaBounds(area), street: frontagePath ? currentLocation.frontage.name ?? '' : '',
          referenceNumbers, checkRowEnds: canMatchRowNumbers, signal,
        });
        return () => setAddressLookup({ ...lookup, result });
      } catch (problem) {
        return () => setAddressLookup({ ...lookup, result: addressResults, error: problem.message });
      }
    });
  }

  const syncNumbers = useEffectEvent(findDoorNumbers);
  useEffect(() => {
    if (visibleOnMap && !busy && !edit && canLookUpNumbers && (!currentLookup || needsMoreAddresses)) syncNumbers();
  }, [visibleOnMap, busy, edit, canLookUpNumbers, currentLookup, needsMoreAddresses]);

  function toggleHouseReview() {
    if (edit) cancelEdit();
    revealHouseRow.current = !reviewingHouse;
    setReviewHouseId(reviewingHouse ? null : selectedId);
  }

  function removeSelectedHouse() {
    const rendered = footprintLayer?.features.find(({ properties }) => properties.houseId === selectedId);
    const outlineId = rendered?.id ?? outlineMatches.claimed.get(selectedId) ?? candidateOutlineId(selected);
    const candidate = location?.candidates.find(({ id }) => id === outlineId);
    const outline = location?.footprints.find(({ id }) => id === outlineId);
    const removal = removalForHouse(selected, candidate, outline);
    if (removal) removedCandidates.current.push(removal);
    forgetVerifiedEntrance(selected?.streetEntrance?.recordKey);
    setHouses((previous) => previous.filter(({ id }) => id !== selectedId));
    setManuallyPlaced(true);
    setReviewedPositions(null);
    chooseHouse(null);
  }

  const estimatedFootprintCount = footprintLayer?.features.filter(({ properties }) => properties.estimated).length ?? 0;
  const inferredNumber = selected && numbers[selected.id];
  const selectedDraft = selected?.entry ?? selected?.number ?? selected?.photoNumber ?? '';
  const listedAddresses = new Set(addressRows.flatMap(({ address }) => address ? [address] : []));
  const inferredHouses = addressRows.filter(({ state }) => state === 'inferred').length;
  // The active frontage scopes both the evidence query and the directory lookup.
  const unassignedAddresses = addressResults?.addresses.filter((address) =>
    !listedAddresses.has(address) && !viewNumbers.has(address.number)) ?? [];
  const retryBuildings = frontageUnavailable || locationError;
  const retryNumbers = currentLookup?.error || addressResults?.failures;
  const retryStreet = plateChecks.failed || entranceChecks.failed;
  const showHouseCount = Boolean(currentLocation || houses.length || located.size);
  const satelliteCount = mapFootprints?.features.filter(({ properties }) => properties.linked).length ?? 0;
  const unmatchedRows = satellite ? candidates.filter(({ house }) => !covered.has(house.id)) : [];
  const noNumberLabel = surveyHeld || currentEvidence?.status === 'paused' ? '门牌待查'
    : checkingDoorEvidence ? '正在找门牌…'
      : currentEvidence?.sourceEngine === 'google_survey' ? '门牌未对应到这户' : '未读到门牌';
  const hasUnsurveyedSlots = !householdReport?.counts.counted || householdReport.scopeStatus === 'cold_survey' ||
    householdReport.households.some(s => s.countBasis && s.needsCapture !== false);
  const canRetrySelection = Boolean(visibleOnMap && evidenceStreet && !checkingDoorEvidence && currentEvidence && hasUnsurveyedSlots &&
    (currentEvidence.status === 'paused' || currentEvidence.error ||
      (currentEvidence.status === 'stored_selection' && (!householdReport?.counts.counted || householdReport.counts.pending ||
        householdReport.counts.conflict || householdReport.counts.gap)) ||
      (currentEvidence.sourceEngine === 'google_survey' && (houses.length > located.size || satellite?.unresolved.length))));
  const retryLabel = householdReport?.counts.counted ? '调查尚未取景的户位' : '继续查这个选区';
  let selectionMessage = areaEvidenceMessage(checkingDoorEvidence ? null : currentEvidence);
  if (liveProgress?.message) selectionMessage = `调查中 · ${liveProgress.message}`;
  else if (retrying) selectionMessage = surveyHeld ? '正在开启自动找门牌…' : '正在安排这个选区的取景…';
  else if (surveyHeld && currentEvidence?.reason === 'global_hold') {
    selectionMessage = currentEvidence.scanned ? `此选区已查 ${currentEvidence.scanned} 个视角，可继续。` : '此选区正在等待开始。';
  }
  function retrySelection() {
    setError('');
    setAreaProgress(null);
    const release = surveyHeld
      ? requestAddress('investigate', { operation: 'survey-activity', command: 'release' }, AbortSignal.timeout(8000))
        .then(() => { window.dispatchEvent(new Event('alamat-survey-change')); }, error => error)
      : null;
    setSelectionRetry({ area, street: evidenceStreet, release,
      jobId: investigatedEvidence?.jobId ?? investigatedEvidence?.report?.jobId });
  }
  const progress = busy || (visibleOnMap && !currentLocation && !locationError ? '正在识别建筑与门牌…' : '')
    || (plateChecks.running ? '正在放大街景读门牌…' : '')
    || (entranceChecks.running ? '正在用街景定位入口…' : '');
  const hasInventory = Boolean(householdReport?.households.length);
  const hasSummary = householdReport && (hasInventory || !(houses.length || located.size));
  const houseByCandidate = new Map(addressRows.map((row) => [candidateOutlineId(row.house), row]));
  const outsideInventory = (row) => !inventoryById.has(candidateOutlineId(row.house));
  const otherHouses = rows.filter((row) => row.house && outsideInventory(row));
  const otherCandidates = (satellite ? unmatchedRows : candidates).filter(outsideInventory);
  const manualRows = hasInventory ? otherHouses : [];
  const manualCandidates = !satellite || hasInventory ? otherCandidates : [];
  const streetEvidence = rows.filter((row) => row.view);
  const batchJob = surveyReport?.jobId ?? (currentEvidence?.sourceEngine === 'google_survey' ? currentEvidence.jobId : null) ?? linkedJob;

  function renderHouseActions({ house, number, index }, ordinal = index + 1) {
    const evidence = house.streetEntrance ? null : evidenceByHouse.get(house.id);
    const proof = evidence ? { houseNumber: evidence.number, verified: true, facade: evidence.facade,
      point: { lng: evidence.point[0], lat: evidence.point[1] }, approachStreet: evidence.approachStreet ?? evidenceStreet,
      viewpoint: evidence.viewpoint ?? evidence.facade?.viewpoint, footprint: evidence.footprint } : null;
    const actionsId = `house-actions-${index}`;
    const reviewId = `house-review-${index}`;
    return (
      <div id={actionsId} className="address-house-detail">
        {evidenceStreet && !proof ? <p>门前道路 · {evidenceStreet}</p> : null}
        {proof ? <AddressEvidence result={proof} onOpen={(view) => {
          if (view.preferStreet) onStreet(getStreetRow(house.id));
          else onAddressClue(view);
        }} /> : null}

        <div className="address-actions address-house-actions">
          {!number && canRetrySelection && <button type="button" className="button compact button-primary"
            onClick={retrySelection}>{retryLabel}</button>}
          {proof ? null : <button type="button" className="button compact" disabled={!!busy || !!edit}
            onClick={() => onStreet(getStreetRow(house.id))}>看街景</button>}
          <button type="button" className="button compact" disabled={!!busy} aria-expanded={reviewingHouse}
            aria-controls={reviewingHouse ? reviewId : undefined} onClick={toggleHouseReview}>校对</button>
        </div>
        {notice && !reviewingHouse ? <p role="status">{notice}</p> : null}
        {reviewingHouse ? (
          <form id={reviewId} className="address-form" onSubmit={confirmNumber}>
            <label>第 {ordinal} 户门牌
              <input value={selectedDraft} placeholder={visibleNumber(house) ?? '输入门牌'}
                onChange={(event) => update(house.id, { entry: event.target.value })} disabled={!!busy} />
            </label>
            <div className="address-actions">
              <button type="submit" className="button compact button-primary" disabled={!!busy}>确认门牌</button>
              {house.number ? <button type="button" className="button compact" disabled={!!busy}
                onClick={() => update(house.id, {
                  number: undefined, entry: undefined, photoNumber: undefined, photoCandidates: undefined,
                  photoName: undefined, streetEntrance: undefined,
                  ...(house.streetEntrance && {
                    coordinates: housePosition(house), gateLocated: true, mappedOutlineId: mappedOutlineFor(house),
                  }),
                })}>清除门牌</button> : null}
            </div>
            {error ? <p className="address-error" role="alert">{error}</p> : null}
            <label className="address-file">上传门面照读号
              <input type="file" accept="image/jpeg,image/png" onChange={readPhoto} disabled={!!busy} />
            </label>
            {house.photoName ? <p className="address-photo-source" title={house.photoName}>照片 · {house.photoName}</p> : null}
            {house.photoNumber && inferredNumber && house.photoNumber !== inferredNumber ? (
              <p className="address-error">照片候选 {house.photoNumber} 与顺序推算 {inferredNumber} 不同。请核对门口。</p>
            ) : null}
            <PhotoNumberEvidence candidates={house.photoCandidates} onChoose={(number) => update(house.id, { entry: number })} />
            {notice ? <p role="status">{notice}</p> : null}
            <div className="address-actions">
              <button type="button" className="button compact" disabled={!!busy} aria-pressed={edit === 'move'}
                onClick={() => setEdit(edit === 'move' ? null : 'move')}>移动户位</button>
              <button type="button" className="button compact" disabled={!!busy} onClick={removeSelectedHouse}>移除标记</button>
            </div>
            {edit === 'move' ? <p>在地图上点选这户的新位置。</p> : null}
          </form>
        ) : null}
      </div>
    );
  }

  function renderHouseRow(row, needsAssociation = false) {
    const { house, number, address, state, index } = row;
    const active = house.id === selectedId && edit !== 'row';
    const verified = state === 'confirmed';
    const showStatus = verified || (!busy && number);
    const actionsId = `house-actions-${index}`;
    return (
      <li key={house.id} ref={active ? activeHouseRow : null}>
        <button type="button" className="address-row" disabled={!!busy || edit === 'row'}
          aria-expanded={active} aria-controls={active ? actionsId : undefined}
          onClick={() => {
            revealHouseRow.current = !active;
            chooseHouse(active ? null : house.id);
          }}>
          <span>第 {index + 1} 户</span>
          <strong title={address?.address} data-missing={needsAssociation || !number || undefined}>
            {needsAssociation ? '待关联门牌' : number || noNumberLabel}
          </strong>
          {showStatus && !needsAssociation ? <span className="address-row-state" data-verified={verified} title={statusLabel(house)}>
            {verified ? (house.streetEntrance || evidenceByHouse.has(house.id) ? '入口已核对' : '户位门牌已核对')
              : state === 'inferred' ? '推定' : '门牌待核对'}
          </span> : null}
        </button>
        {active && renderHouseActions(row)}
      </li>
    );
  }

  function renderSlotActions(slot) {
    const row = houseByCandidate.get(slot.candidateId);
    if (!row) return null;
    if (row.house.id === selectedId && edit !== 'row') {
      return <div ref={activeHouseRow}>{renderHouseActions(row, slot.order)}</div>;
    }
    return <button type="button" className="button compact" disabled={!!busy || !!edit}
      onClick={() => chooseHouse(row.house.id)}>查看街景与校对</button>;
  }

  return (
    <section className="address-content" aria-label="门牌识别">
      {hasSummary ? <HouseholdSummary report={householdReport} scope="当前选区" refresh={refreshHouseholds} />
        : (householdReport || householdsFailed) && showHouseCount ? (
          <p className="address-summary" role="status"><strong>{satellite ? satelliteCount : houses.length} 个地图候选户位</strong>
            <span>已核对入口 {located.size} 户{inferredHouses > 0 && ` · 按邻户推测 ${inferredHouses} 户`}</span></p>
        ) : null}
      {!householdReport && <HouseholdResults failed={householdsFailed} refresh={refreshHouseholds} />}
      <RegistryPlateResults plates={reviewedPlates} map={map} Marker={Marker} visible={visibleOnMap && !editing} />
      <SelectionPhotos geometry={selection.geometry} polling={checkingDoorEvidence} preferredJobId={batchJob}
        batchPage={batchJob === linkedJob ? linkedSurvey?.batchPage : null}
        counts={householdReport?.counts} reviewedPlates={reviewedPlates}>
        {streetEvidence.some(({ view }) => view.displayPoint && !view.verified) &&
          <label className="photo-map-layer"><input type="checkbox" checked={showPhotoClues}
            onChange={(e) => setPhotoLayer({ area, show: e.target.checked })} />在地图显示街景读数线索</label>}
      </SelectionPhotos>
      {householdReport ? <HouseholdResults selection report={householdReport} refresh={refreshHouseholds}
        map={map} Marker={Marker} visible={visibleOnMap && !editing && !showCandidates} onExpand={onExpand} renderActions={renderSlotActions} />
        : <UnlocatedReadings readings={surveyReport?.unlocatedReadings ?? currentEvidence?.unlocatedReadings} />}
      {!hasInventory && (householdReport || householdsFailed) && (otherHouses.length > 0 || (satellite && otherCandidates.length > 0)) &&
        <ul className="address-list" aria-label="地图候选户位">{otherHouses.map((row) => renderHouseRow(row))}
          {satellite && otherCandidates.map((row) => renderHouseRow(row, true))}</ul>}
      {unassignedAddresses.length ? (
        <details className="address-unassigned">
          <summary>地图地址线索 <span>{unassignedAddresses.length} 条</span></summary>
          <p>来自 Esri 地址库，点号码可查看地址点附近的街景。</p>
          <ul>
            {unassignedAddresses.map((clue) => {
              const { number, street, point, address } = clue;
              const shared = addressResults.addresses.some((other) => other !== clue && distanceBetween(point, other.point) <= 1);
              const reason = clue.ambiguous ? '同号有多个地址点' : shared ? '多户共用地址点' : '';
              return <li key={`${street}:${number}`}>
                <button type="button" className="button compact" disabled={Boolean(reason)} title={reason || address}
                  aria-label={reason ? `${number} 号 · ${reason}` : `查看 ${number} 号地址点附近街景`}
                  onClick={() => onAddressClue({ houseNumber: number, directoryClue: true, frontagePath,
                    point: { lng: point[0], lat: point[1] } })}>
                  {number}{reason && ` · ${reason}`}
                </button>
              </li>;
            })}
          </ul>
        </details>
      ) : null}
      {progress && <div className="address-notices" role="status"><p>{progress}</p></div>}
      {evidenceStreet && (checkingDoorEvidence || surveyHeld || canRetrySelection || currentEvidence?.error
        || currentEvidence?.status === 'paused' || (!hasInventory && !streetNumbers.size)) ? <div className="address-notices" aria-live="polite">
        {surveyHeld && <p><strong>自动找门牌已暂停</strong></p>}
        {(checkingDoorEvidence || !hasInventory || currentEvidence?.status === 'paused' || currentEvidence?.error) && <p>{selectionMessage}</p>}
        {surveyHeld && canRetrySelection && <p>开启后，新的画框和地址搜索也会自动找门牌。</p>}
        {canRetrySelection && <button type="button" className="button compact button-primary" onClick={retrySelection}>
          {retryLabel}
        </button>}
      </div> : !evidenceStreet && currentLocation && houses.length ? <div className="address-notices">
        <p>{satellite && currentLocation.frontage?.status === 'ambiguous'
          ? '选区内有不同临街方向。可缩小到同侧房排继续核查门牌。'
          : '暂未确定临街道路。可输入带邮编的地址，继续核查这个选区。'}</p>
      </div> : null}
      {((error && !reviewingHouse) || retryBuildings || retryNumbers || retryStreet) ? (
        <div className="address-notices">
          {error && !reviewingHouse ? <p className="address-error" role="alert">{error}</p> : null}
          {locationError ? <p className="address-error" role="alert">{locationError}</p> : null}
          {currentLookup?.error ? <p className="address-error" role="alert">{currentLookup.error}</p> : null}
          {frontageUnavailable ? <p>门前道路暂不可用。</p> : null}
          {addressResults?.failures ? <p>部分门牌查询失败。</p> : null}
          {retryStreet ? (
            <>
              <p role="status">部分街景暂时无法核查。</p>
              <button type="button" className="button compact" disabled={entranceChecks.running} onClick={() => {
                if (plateChecks.failed) plateChecks.retry();
                else entranceChecks.retry();
              }}>重试街景核对</button>
            </>
          ) : null}
          {!busy && !edit && (retryBuildings || retryNumbers) ? (
            <button type="button" className="button compact" onClick={retryBuildings ? () => findCandidates(true) : findDoorNumbers}>重试识别</button>
          ) : null}
        </div>
      ) : null}
      {!hasInventory && satellite && (satellite.unresolved.length > 0 || satellite.coverage < 1) && (
        <div className="address-notices">
          {satellite.unresolved.length > 0 && <p>{satellite.unresolved.length} 段待分户</p>}
          {satellite.coverage < 1 && <p>选区内部分范围缺高清影像。</p>}
        </div>
      )}
      {(householdReport?.streetCounts || householdReport?.blindCheck?.length > 0 || currentEvidence || streetEvidence.length > 0 || photoReviews?.length > 0 || liveProgress) &&
        <details className="selection-survey-details">
          <summary>调查详情与整街进度</summary>
          <div>
            <HouseholdSurveyDetails report={householdReport} />
            {photoReviews?.length > 0 && (
              <div className="address-photo-reviews">
                {photoReviews.map(({ batch, href, photoCount }) => (
                  <a key={batch} className="button compact" href={href}>
                    查看照片与反馈 · {batch === (surveyReport?.jobId ?? currentEvidence?.jobId) ? '' : '历史 '}{photoCount} 张
                  </a>
                ))}
              </div>
            )}
            <InvestigationViews views={liveProgress?.checkedViews ?? currentEvidence?.checkedViews}
              stopReason={currentEvidence?.streetWalk?.stopReason} elapsedMs={currentEvidence?.elapsedMs} usage={currentEvidence?.usage} />
            {surveyReport?.doors.filter((row) => row.status === 'read' && !viewNumbers.has(row.number)).map((row) =>
              <AddressEvidence key={row.number} result={{ houseNumber: row.number, observedLiteral: row.literal,
                rawLiteral: row.rawLiteral,
                surveyJob: surveyReport.jobId, viewpoint: row.viewpoint, cameras: row.cameras }} onOpen={onAddressClue} />)}
            {currentEvidence?.plateClues?.length ? <details className="address-notices">
              <summary>附近的门牌照片 · 入口待核对</summary>
              {currentEvidence.plateClues.filter(({ plate }) => hasFacadePhoto(plate)).map(({ number, plate }) => (
                <AddressEvidence key={number} result={{ houseNumber: number, facade: plate }} onOpen={onAddressClue} />
              ))}
            </details> : null}
            {streetEvidence.length > 0 && (
              <ul className="address-list" aria-label="街景定位记录">
                {streetEvidence.map((row) => {
                  const view = row.view;
                  const literal = view.observedLiteral ?? (view.streetRead ?? view.facade ?? view.streetReview)?.literal ?? row.number;
                  const action = view.verified ? '已存门口街景' : view.inferredRange ? '推定位置' : view.rawLiteral ? '门牌格式推定'
                    : view.streetRead || view.displayPoint ? '门牌实读街景'
                    : view.facade ? '已对照门面的街景' : '已核对街景';
                  const entranceEstimate = view.verified ? undefined : entranceEstimates.get(row.number);
                  const status = view.verified ? '入口已核对' : view.inferredRange ? `推定 · ${view.inferredRange.join(' 和 ')} 之间`
                    : view.rawLiteral ? '格式推定 · 待核对' : view.displayPoint ? (view.cameras === 1 ? '单机位读数 · 待核对住户' : '照片读数 · 待核对住户')
                      : entranceEstimate ? '入口估算' : '入口待定位';
                  const street = !evidenceStreet ? view.street : null;
                  return (
                    <li key={`street:${view.addressId ?? row.number}`}>
                      <button type="button" className="address-row address-proof-row"
                        aria-label={[`查看 ${row.number} 号${action}`, street].filter(Boolean).join(' · ')} aria-description={status}
                        onClick={() => onAddressClue({ ...view, entranceEstimate, preferStreet: true })}>
                        <strong>{literal}{street ? <small>{street}</small> : null}</strong>
                        <span className="address-row-state" data-verified={view.verified || undefined}>{status}</span>
                      </button>
                    </li>
                  );
                })}
              </ul>
            )}
          </div>
        </details>}
      {showHouseCount || locationError ? (
        <div className="address-footer">
          {!busy && currentLocation && !houses.length ? (
            <p>{currentLocation.footprintCount ? '已找到建筑轮廓，打开「补录户位」查看。' : '地图数据暂缺这个选区的建筑轮廓。'}</p>
          ) : null}
          <details className="address-review-tools" onToggle={(event) => {
            if (event.target !== event.currentTarget) return;
            setDetailsOpen(event.currentTarget.open);
            if (!event.currentTarget.open && (edit === 'row' || edit === 'add')) cancelEdit();
          }}>
            <summary>{houses.length ? '编辑地图户位' : '补录户位'}</summary>
            <div>
              {(manualRows.length > 0 || manualCandidates.length > 0) ? (
                <ul className="address-list address-candidate-list" aria-label="建筑候选位置">
                  {manualRows.map((row) => renderHouseRow(row))}
                  {manualCandidates.map((row) => renderHouseRow(row, true))}
                </ul>
              ) : null}
              {estimatedFootprintCount ? <p>橙色虚线 · 估算 {estimatedFootprintCount} 户</p> : null}
              {currentLocation?.needsCount && !reviewed ? <p>户数与门口位置待核对。</p> : null}
              {frontagePath ? <p>门前道路 · {currentLocation.frontage.name || '选区旁的道路'}</p> : null}
              {currentLocation?.frontage?.status === 'ambiguous' ? <p>门前道路待定，可在街景小地图点选蓝线。</p> : null}
              {canPlaceRow && edit !== 'row' ? (
                rowForm ? <form className="address-row-form" onSubmit={(event) => {
                  event.preventDefault();
                  setRowStart(null);
                  setEdit('row');
                  setError('');
                }}>
                  <label>这一排有几户？<input type="number" min="2" max="300" step="1" required
                    value={rowCount} placeholder="例如 18" onChange={(event) => setRowCount(event.target.value)} /></label>
                  <button type="submit" className="button compact button-primary">选首尾门口</button>
                </form> : <button type="button" className="button compact" onClick={() => setRowForm(true)}>{rowAxis ? '重新布点' : '按户数布点'}</button>
              ) : null}
              {edit === 'row' ? (
                <div className="address-actions">
                  <p role="status">{rowStart ? '点击这排最后一户的门口。' : '点击这排第一户的门口。'}</p>
                  <button type="button" className="button compact" onClick={cancelEdit}>取消布点</button>
                </div>
              ) : null}
              <div className="address-actions">
                <button type="button" className="button compact" disabled={!!busy || edit === 'row'} aria-pressed={edit === 'add'} onClick={() => setEdit(edit === 'add' ? null : 'add')}>补一户</button>
                <button type="button" className="button compact" disabled={!!busy || !houses.length || reviewed || overlapping || !!edit}
                  onClick={() => setReviewedPositions(new Map(ordered.map(({ id, coordinates }) => [id, coordinates])))}>
                  {reviewed ? '户位已核对' : '确认每户位置'}</button>
                {reviewed ? (
                  <button type="button" className="button compact" disabled={!!busy || !!edit}
                    onClick={() => setBatchReview({ area, positions: reviewPositions })}>批量读门牌</button>
                ) : null}
              </div>
              {edit === 'add' ? <p>在地图上点选新户位。</p> : null}
              {rowAxis && !reviewed ? <p>按等距布点。请先对照实际门口调整。</p> : null}
              {overlapping ? <p className="address-error" role="status">有户位重叠，请移动或移除其中一个标记。</p> : null}
              {reviewed && located.size < 2 ? <p>系统会检查实读锚点之间的连续户位。</p> : null}
              {reviewed && batchReview?.area === area && batchReview.positions === reviewPositions ? (
                <AddressPhotoBatch houses={ordered} onRead={savePhoto} onClose={() => setBatchReview(null)} />
              ) : null}
            </div>
          </details>
          {location || addressResults ? <p className="address-credits">
            {location ? <a href="https://docs.overturemaps.org/attribution/" target="_blank" rel="noreferrer">© Overture Maps Foundation</a> : null}
            {currentLocation?.frontage?.source === 'OpenStreetMap' ? <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noreferrer">© OpenStreetMap contributors</a> : null}
            {addressResults ? <a href="https://developers.arcgis.com/rest/geocode/" target="_blank" rel="noreferrer">© Esri</a> : null}
          </p> : null}
        </div>
      ) : null}
    </section>
  );
}
