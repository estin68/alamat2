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
  let roofText = '等待查看这户的卫星图。';
  if (roof === 'gate_only') roofText = /转角|角落/.test(boundary?.cue || '') ? '转角处的屋顶归属仍待核对。' : '这处屋顶的归属仍待核对。';
  else if (roof === 'roof_matched') roofText = '街景中的大门与这处屋顶已对上。';
  else if (inspectedRoof) roofText = '地图上已标出这户的调查范围。';

  const photoConfirmed = run.source === 'google' && house.result?.ownershipVerified && house.result?.readsAgreed;
  const source = house.savedConfirmation && reason === 'saved_confirmation' ? '已有记录确认'
    : house.reviews?.findLast(review => review.action !== 'located')?.action?.startsWith('correct') ? '人工确认' : photoConfirmed ? '街景已确认' : '已确认';
  const state = predictionBatchStatus(run.predictionVerification, run.state);
  const live = run.state === 'running' && ['capture', 'read'].includes(run.phase) && !disconnected && !run.problem?.retryAt &&
    !['queued', 'running', 'paused', 'failed'].includes(state) && run.cameraActivity?.houseId === house.id
    ? cameraStatus(run) : null;
  const activity = live?.title;
  const activeStep = activity ? (run.phase === 'read' ? 'plate' : 'gate') : null;
  const recentReason = reason || house.gateResult?.reason;
  let plateText = kind === 'pending' ? '等待识别门牌。' : '街景里还没有可核实的门牌。';
  if (recentReason === 'wrong_house') plateText = '照片中的号码可能属于隔壁，仍待核实。';
  else if (kind !== 'pending' && labels[recentReason]) plateText = labels[recentReason];
  if (kind === 'confirmed') plateText = source;
  if (kind === 'partial') plateText = '部分读清，完整门牌仍待核实。';
  if (kind === 'predicted') plateText = '按同排已确认的门牌推算，仍待街景核实。';
  const ownProgress = Boolean(house.readDone || plate || kind === 'unresolved');
  return {
    roof: { title: '查看卫星图', text: roofText, state: inspectedRoof ? 'done' : 'waiting' },
    gate: { title: gateFree ? '定位入户门' : '定位临街大门',
      text: entrance ? (gateFree ? '已找到这户的入户门。' : '已找到这户的大门。')
        : house.entrance?.gateSeen && house.effective?.entranceStatus === 'estimated'
          ? '街景已拍到大门，入口坐标为估算位置。'
          : house.captureDone ? '已检查门面，入口位置仍待核对。' : '等待核对这户的入口。',
      state: entrance ? 'done' : 'waiting' },
    plate: { title: '核实门牌', text: plateText, state: kind === 'confirmed' ? 'done' : 'waiting', kind, plate },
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
