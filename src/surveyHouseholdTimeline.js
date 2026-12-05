import { ui } from './appLanguage.js';
import { houseOutcome } from './surveyHouseOutcomes.js';
import { cameraStatus } from './surveyTimeline.js';
import { predictionBatchStatus } from './surveyPredictionVerification.js';

export function surveyEntrance(house) {
  const effective = house.effective;
  if (effective?.entranceStatus === 'verified' && effective.primary) return effective.primary;
  if (effective?.reviewStatus === 'rejected' || house.reviews?.findLast(review => review.action !== 'located')?.action === 'rejected') return null;

  return house.gateBoundary?.mapPoint || house.gateBoundary?.point || null;
}

export function householdTimeline(house, run, labels = {}, disconnected = false) {
  const { kind, plate, reason } = houseOutcome(house);
  const boundary = house.gateBoundary;
  const entrance = surveyEntrance(house);
  const gateFree = house.effective?.entranceStatus === 'verified' && house.effective.surface
    ? house.effective.surface === 'door' : Boolean(house.entrance?.gateFree);
  const roof = house.boundaryStatus;
  const outline = 'mapGeometry' in house ? house.mapGeometry : house.geometry;
  const inspectedRoof = Boolean(roof || outline);
  let roofText = ui('等待查看这户的卫星图。', 'Waiting to inspect the satellite image for this home.');
  if (roof === 'gate_only') roofText = /转角|角落|\bcorner\b/i.test(boundary?.cue || '') ? ui('转角处的屋顶归属仍待核对。', 'The roof at the corner still needs to be matched to a home.') : ui('这处屋顶的归属仍待核对。', 'This roof still needs to be matched to a home.');
  else if (roof === 'roof_matched') roofText = ui('街景中的大门与这处屋顶已对上。', 'The gate in Street View matches this roof.');
  else if (inspectedRoof) roofText = ui('地图上已标出这户的调查范围。', 'The map shows the area surveyed for this home.');

  const photoConfirmed = run.source === 'google' && house.result?.ownershipVerified && house.result?.readsAgreed;
  const source = house.savedConfirmation && reason === 'saved_confirmation' ? ui('已有记录确认', 'Confirmed in a saved record')
    : house.reviews?.findLast(review => review.action !== 'located')?.action?.startsWith('correct') ? ui('人工确认', 'Confirmed by a reviewer') : photoConfirmed ? ui('街景已确认', 'Confirmed from Street View') : ui('已确认', 'Confirmed');
  const state = predictionBatchStatus(run.predictionVerification, run.state);
  const live = run.state === 'running' && ['capture', 'read'].includes(run.phase) && !disconnected && !run.problem?.retryAt &&
    !['queued', 'running', 'paused', 'failed'].includes(state) && run.cameraActivity?.houseId === house.id
    ? cameraStatus(run) : null;
  const activity = live?.title;
  const activeStep = activity ? (run.phase === 'read' ? 'plate' : 'gate') : null;
  const recentReason = reason || house.gateResult?.reason;
  let plateText = kind === 'pending' ? ui('等待识别门牌。', 'Waiting to read the house number.') : ui('街景里还没有可核实的门牌。', 'Street View has not shown a verifiable house number yet.');
  if (recentReason === 'wrong_house') plateText = ui('照片中的号码可能属于隔壁，仍待核实。', 'The number in the photo may belong to a neighbour. It still needs verification.');
  else if (kind !== 'pending' && labels[recentReason]) plateText = labels[recentReason];
  if (kind === 'confirmed') plateText = source;
  if (kind === 'partial') plateText = ui('部分读清，完整门牌仍待核实。', 'Partially legible. The full house number still needs verification.');
  if (kind === 'predicted') plateText = ui('按同排已确认的门牌推算，仍待街景核实。', 'Estimated from confirmed numbers on the same row. Street View verification is pending.');
  const ownProgress = Boolean(house.readDone || plate || kind === 'unresolved');
  return {
    roof: { title: ui('查看卫星图', 'Inspect satellite imagery'), text: roofText, state: inspectedRoof ? 'done' : 'waiting' },
    gate: { title: gateFree ? ui('定位入户门', 'Locate the front door') : ui('定位临街大门', 'Locate the street-facing gate'),
      text: entrance ? (gateFree ? ui('已找到这户的入户门。', 'The front door has been located.') : ui('已找到这户的大门。', 'The gate has been located.'))
        : house.entrance?.gateSeen && house.effective?.entranceStatus === 'estimated'
          ? ui('街景已拍到大门，入口坐标为估算位置。', 'Street View shows the gate. The entrance coordinates are estimated.')
          : house.captureDone ? ui('已检查门面，入口位置仍待核对。', 'The frontage has been checked. The entrance location still needs review.') : ui('等待核对这户的入口。', 'Waiting to check this home’s entrance.'),
      state: entrance ? 'done' : 'waiting' },
    plate: { title: ui('核实门牌', 'Verify the house number'), text: plateText, state: kind === 'confirmed' ? 'done' : 'waiting', kind, plate },
    activeStep, activity,
    preferred: activeStep || (ownProgress ? 'plate' : entrance || house.captureDone ? 'gate' : 'roof'),
  };
}

export function selectedStoryStep(houseId) {
  const params = new URLSearchParams(window.location.search);
  const step = params.get('step');
  return params.get('house') === houseId && ['roof', 'gate', 'plate', 'none'].includes(step) ? step : null;
}

export function rememberStoryStep(houseId, step) {
  const url = new URL(window.location.href);
  if (url.searchParams.get('house') !== houseId) return;
  url.searchParams.set('step', step);
  window.history.replaceState(null, '', url);
}
