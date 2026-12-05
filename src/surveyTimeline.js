import { houseOutcome } from './surveyHouseOutcomes.js';
import { predictionBatchStatus } from './surveyPredictionVerification.js';

const CAMERA_COPY = {
  metadata: house => `Finding a Street View position for ${house}`,
  camera_preview: house => `Inspecting the facade of ${house}`,
  camera_vision: house => `Finding a clear angle for ${house}`,
  exterior: house => `Framing a front view of ${house}`,
  capture: house => `Capturing Street View for ${house}`,
  geometry: house => `Locating the entrance to ${house}`,
  inspect: house => `Checking the photos for ${house}`,
  repair: house => `Adjusting the camera for ${house}`,
  camera_repair: house => `Adjusting the camera for ${house}`,
  plate_agent: house => `Looking for the number on ${house}`,
  plate: house => `Reading the number on ${house}`,
  frontage_sign: house => `Looking for a number at the entrance to ${house}`,
  plate_crop: house => `Reading the number close-up for ${house}`,
  plate_focus: house => `Zooming in to verify the number on ${house}`,
  plate_ownership: house => `Checking whether the number belongs to ${house}`,
  mounted_marker: house => `Checking where the number is mounted on ${house}`,
  magnify: house => `Enlarging the number on ${house}`,
  native: house => `Taking a close-up of the number on ${house}`,
  reframe: house => `Reframing the photo for ${house}`,
  move: house => `Trying another angle for ${house}`,
  finish_surface: house => `Reviewing the entrance photos for ${house}`,
};

function meter(done, total, unit, verb = 'Processed') {
  return {
    text: `${verb} ${done}${total ? ' / ' + total : ''} ${unit}`,
    total,
    done,
  };
}

export function cameraStatus(run) {
  const action = run.cameraActivity?.action;
  const house = run.houses.find(item => item.id === run.cameraActivity?.houseId);
  if (!house || !action) return {};
  const label = `home ${house.order}`;
  const shots = (house.shots || []).filter(shot => (shot.outlineVersion ?? 1) === (house.outlineVersion ?? 1));
  if (action === 'photo' || action === 'native_photo') {
    const planned = shots.findLast(shot => shot.state === 'planned');
    if (planned?.role === 'detail') return { title: `Taking a close-up of the number on ${label}` };
    if (planned?.role === 'gate') return { title: `Photographing the gate at ${label}` };
    if (planned?.role === 'door') return { title: `Photographing the front door of ${label}` };
    if (planned?.role === 'exterior') {
      const angle = planned.pose?.viewAngle === 'frontal' ? 'front view' : 'facade view';
      return { title: `Capturing a ${angle} of ${label}` };
    }
    return { title: `Capturing Street View for ${label}` };
  }
  const title = CAMERA_COPY[action]?.(label);
  const observed = shots.findLast(shot => shot.reading);
  const detail = action === 'move' && observed?.reading?.reason === 'occluded'
    ? 'The previous photo had an obstructed entrance or number.' : null;
  return title ? { title, ...(detail && { detail }) } : {};
}

export function latestSurveyPhoto(houses) {
  let latest;
  for (const house of houses) {
    for (const shot of house.shots || []) {
      if (!shot.photoUrl || !shot.sha256 || shot.reading?.reason === 'wrong_house' ||
          (shot.outlineVersion ?? 1) !== (house.outlineVersion ?? 1)) continue;
      if (latest && (shot.capturedAt || 0) <= (latest.shot.capturedAt || 0)) continue;
      latest = { order: house.order, shot };
    }
  }
  if (!latest) return null;
  const { order, shot } = latest;
  const zoom = shot.reading?.zoom;
  const crop = zoom?.photoUrl && zoom.sourceDigest === shot.sha256 ? zoom.photoUrl : null;
  return { order, url: crop || shot.photoUrl, caption: crop ? 'Number close-up' : `Street View photo ${shot.attempt}` };
}

export function surveyTimeline(run, disconnected = false) {
  const p = run.progress;
  const batch = run.predictionVerification;
  const batchState = predictionBatchStatus(batch, run.state);
  const verifying = ['queued', 'running', 'paused', 'failed'].includes(batchState);
  let current, previous, next, progress, detail;
  let state = 'running';

  if (verifying) {
    previous = 'Estimated numbers using the numbering pattern along the row.';
    current = 'Checking estimated numbers in Street View';
    next = 'Update the number statuses on the map.';
    progress = meter(batch.done, batch.total, 'homes', 'Checked');
  } else if (run.state === 'outlined') {
    previous = 'Reviewed satellite imagery and available Street View for the area.';
    current = p.total ? `Mapped ${p.total} home outlines` : 'Home outlines ready';
    detail = p.total ? 'Review the outlines, then start taking photos.' : 'There are no home outlines to photograph in this area.';
    if (run.roofSummary) {
      const { paired, roofOnly, gateOnly } = run.roofSummary;
      current = `Matched ${paired} roof outlines to gates`;
      detail = `Dashed outlines mark ${roofOnly} possible roofs. For ${gateOnly} homes, only the gate is located. Select a gate to see the Street View evidence.`;
    }
    state = 'complete';
  } else if (run.phase === 'partition') {
    const { segments, total } = run.partition || {};
    previous = 'The survey area is selected.';
    current = 'Finding homes in satellite imagery';
    detail = 'Find homes along the street, then use Street View to check each entrance.';
    progress = meter(p.tiles, total, 'satellite images', 'Reviewed');
    next = 'Check each gate along the street.';
    if (segments || (total && p.tiles >= total)) {
      previous = `Reviewed ${p.tiles} satellite images of the area.`;
      current = segments?.done < segments?.total ? 'Counting gates along the street' : 'Organizing home outlines';
      detail = segments ? 'Outlines appear on the map as street entrances are verified.' : 'Identifying street segments to check in Street View.';
      progress = segments ? meter(segments.done, segments.total, 'street segments', 'Checked') : null;
      if (Number.isInteger(run.partition?.roofReviews)) {
        current = 'Matching roof outlines to gates in Street View';
        detail = run.partition.roofReviews ? `Completed ${run.partition.roofReviews} Street View rechecks.` : 'Checking the gateposts and driveways that lead to each roof.';
        progress = null;
      }
      next = run.previewOnly ? 'Start taking photos once the outlines are ready.' : 'Photograph each home once the outlines are ready.';
    }
  } else if (run.phase === 'capture') {
    previous = `Mapped ${p.total} home outlines.`;
    current = 'Photographing each facade';
    progress = meter(p.captured, p.total, 'homes', 'First pass');
    next = 'Look for house numbers in the Street View photos.';
  } else if (run.phase === 'read') {
    const first = run.readRound === 1;
    previous = first || !run.readRound ? 'Completed the first round of Street View photos.' : 'Checked the first round of facade photos.';
    current = first ? 'Looking for house numbers in facade photos' : 'Reading numbers and taking closer photos';
    progress = meter(first ? p.gateRead : p.read, p.total, 'homes', 'Checked');
    next = first ? 'Try different angles for numbers that were hard to read.' : 'Review the evidence and mark estimates where nearby numbers support them.';
  } else if (run.phase === 'report') {
    previous = `Processed the number evidence for ${p.read} homes.`;
    current = 'Organizing survey evidence';
    next = 'View the results for each home on the map.';
  } else {
    const confirmed = run.houses.filter(house => houseOutcome(house).kind === 'confirmed').length;
    previous = `Processed ${p.read} of ${p.total} homes.`;
    current = 'Survey complete';
    detail = `Verified house numbers for ${confirmed} homes.`;
    state = 'complete';
  }

  const paused = run.state === 'paused' || verifying && batchState === 'paused';
  const failed = run.state === 'failed' || verifying && batchState === 'failed';
  if (disconnected) {
    state = 'waiting';
    current = 'Reconnecting';
    detail = 'Showing the last received progress.';
  } else if (paused || failed || run.state === 'cancelled' || run.problem?.retryAt) {
    state = 'waiting';
    current = paused ? 'Survey paused' : failed ? 'Survey interrupted' : run.state === 'cancelled' ? 'Survey canceled' : 'Waiting to retry';
    detail = paused ? 'Resume to pick up where the survey stopped.' : 'The latest progress was saved.';
    next = null;
  } else if (run.state === 'queued' || verifying && batchState === 'queued') {
    state = 'waiting';
    current = 'Waiting for the survey to start';
    detail = null;
  } else if (run.state === 'running' && !verifying && ['capture', 'read'].includes(run.phase)) {
    const camera = cameraStatus(run);
    current = camera.title || current;
    detail = camera.detail || detail;
  }

  return { previous, current, next, progress, detail, state };
}
