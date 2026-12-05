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
  let roofText = 'Waiting for satellite imagery for this home.';
  if (roof === 'gate_only') roofText = /\bcorner\b|转角|角落/i.test(boundary?.cue || '') ? "The corner home's roof boundary still needs review." : 'The roof boundary still needs review.';
  else if (roof === 'roof_matched') roofText = 'The gate in Street View matches this roof.';
  else if (inspectedRoof) roofText = 'The map shows the area surveyed for this home.';

  const photoConfirmed = run.source === 'google' && house.result?.ownershipVerified && house.result?.readsAgreed;
  const source = house.savedConfirmation && reason === 'saved_confirmation' ? 'Verified from a saved record'
    : house.reviews?.findLast(review => review.action !== 'located')?.action?.startsWith('correct') ? 'Manually verified' : photoConfirmed ? 'Verified in Street View' : 'Verified';
  const state = predictionBatchStatus(run.predictionVerification, run.state);
  const live = run.state === 'running' && ['capture', 'read'].includes(run.phase) && !disconnected && !run.problem?.retryAt &&
    !['queued', 'running', 'paused', 'failed'].includes(state) && run.cameraActivity?.houseId === house.id
    ? cameraStatus(run) : null;
  const activity = live?.title;
  const activeStep = activity ? (run.phase === 'read' ? 'plate' : 'gate') : null;
  const recentReason = reason || house.gateResult?.reason;
  let plateText = kind === 'pending' ? 'Waiting to read the number.' : 'No verifiable number found in Street View.';
  if (recentReason === 'wrong_house') plateText = 'This number may belong to a neighboring home.';
  else if (kind !== 'pending' && labels[recentReason]) plateText = labels[recentReason];
  if (kind === 'confirmed') plateText = source;
  if (kind === 'partial') plateText = 'Some characters are legible. The full number still needs verification.';
  if (kind === 'predicted') plateText = 'Estimated from verified numbers along the row. Street View verification is pending.';
  const ownProgress = Boolean(house.readDone || plate || kind === 'unresolved');
  return {
    roof: { title: 'Inspect satellite imagery', text: roofText, state: inspectedRoof ? 'done' : 'waiting' },
    gate: { title: gateFree ? 'Locate the front door' : 'Locate the street gate',
      text: entrance ? (gateFree ? 'Located this home\'s front door.' : 'Located this home\'s gate.')
        : house.entrance?.gateSeen && house.effective?.entranceStatus === 'estimated'
          ? 'Street View shows the gate. Its mapped location is approximate.'
          : house.captureDone ? 'The facade was checked. The entrance location still needs review.' : 'Waiting to check this home\'s entrance.',
      state: entrance ? 'done' : 'waiting' },
    plate: { title: 'Verify the house number', text: plateText, state: kind === 'confirmed' ? 'done' : 'waiting', kind, plate },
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
