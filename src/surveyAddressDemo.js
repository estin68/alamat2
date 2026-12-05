import { evidencePair, gatePhotoUrls, savedHousePhotos } from './surveyHouseEvidence.js';
import { houseOutcome } from './surveyHouseOutcomes.js';

const place = 'Taman Desa Temiang, 70200 Seremban, Negeri Sembilan';
const examples = [
  { plate: '58', street: 'Jalan Desa Temiang 3', runId: 'hs-6f460935ec45485dbbdad1e04dd60d2d', houseId: 'b7c26966f87c28b1a44792adb9f5cc6b' },
  { plate: '61', street: 'Jalan Desa Temiang 1', runId: 'hs-e12f07e08f93412f99086c2b4ec0c93d', houseId: 'a71b58f8f23f5ef9954147ce7f767ae3' },
].map(example => ({ ...example, address: [example.plate, example.street, place].join(', ') }));

function normalizeAddress(address) {
  return address.normalize('NFKC').toLowerCase().replace(/[,.]/g, ' ').replace(/\s+/g, ' ').trim();
}

export function addressSurveyDemoFor(value) {
  const query = normalizeAddress(value).replace(/ malaysia$/, '');
  return examples.find(example => query === normalizeAddress(example.address)
    || query === normalizeAddress(example.plate + ' ' + example.street)) || null;
}

const attempts = {
  exterior: 'Inspect the whole facade',
  door: 'Check the front door and gateposts',
  gate: 'View the gate from another angle',
  detail: 'Zoom in on the house number',
};

const findings = {
  wrong_house: 'The visible number may belong to the neighboring home.',
  incomplete_views: 'This angle leaves part of the entrance out of view, so the number\'s location is uncertain.',
  occluded: 'An obstruction hides the entrance or number.',
  unreadable: 'The number is too blurry to read.',
  not_visible: 'This photo does not clearly show a fixed house number.',
};

function outlineOf(house) {
  return Object.hasOwn(house, 'mapGeometry') ? house.mapGeometry : house.geometry;
}

export function prepareAddressSurveyDemo(example, run) {
  const target = run.houses.find(house => house.id === example.houseId);
  const shot = target?.shots?.find(view => view.attempt === target.result?.attempt);
  const outcome = target && houseOutcome(target);
  if (run.id !== example.runId || run.state !== 'completed' || !run.selection || outcome?.kind !== 'confirmed'
      || outcome.plate !== example.plate || !shot?.photoUrl || !shot.reading?.belongs || shot.reading.literal !== example.plate
      || !target.result.ownershipVerified || !target.result.readsAgreed) {
    throw new Error('No verifiable survey record is available for this address.');
  }
  const { crop } = evidencePair(target);
  if (!crop) throw new Error('The verified number close-up is unavailable.');

  const streetFrames = target.shots.filter(view => view.photoUrl && view.attempt < shot.attempt);
  const gatePhoto = gatePhotoUrls(target.gateBoundary)[0];
  const prediction = target.predictionVerification?.prediction;
  const estimate = prediction?.plate === example.plate && prediction.anchors?.length === 2 &&
    Number.isFinite(prediction.step) &&
    prediction.anchors.every(anchor => run.houses.some(house => house.order === anchor.order &&
      houseOutcome(house).kind === 'confirmed' && houseOutcome(house).plate === anchor.plate)) ? prediction : null;
  const chronology = target.shots.flatMap(view => [
    ...(view === shot && gatePhoto ? [gatePhoto] : []), view.photoUrl, view.reading?.zoom?.detailUrl, view.reading?.zoom?.photoUrl,
  ]).filter(Boolean);
  const photoOrder = new Map(chronology.map((source, index) => [source, index]));
  const proofPhotos = savedHousePhotos(target).map(photo => {
    const view = target.shots.find(item => item.photoUrl === photo.src);
    if (photo.src === crop) return { ...photo, title: 'Number close-up · ' + example.plate, original: shot.photoUrl, caption: 'Google Street View · Close-up read independently' };
    if (!view) return { ...photo, caption: 'Archived view of the entrance' };
    const confirmed = view === shot;
    return { ...photo, title: 'Photo ' + view.attempt + ' · ' + (confirmed ? 'Number verified' : attempts[view.role] || 'Inspect Street View'),
      caption: confirmed ? 'The number matches this entrance.' : findings[view.reading?.reason] || 'This photo could not verify the number.',
      box: confirmed ? view.reading.box : null };
  }).sort((a, b) => (photoOrder.get(a.src) ?? chronology.length) - (photoOrder.get(b.src) ?? chronology.length));
  const framePhoto = source => proofPhotos.find(photo => photo.src === source);
  const frameFor = view => {
    const photo = framePhoto(view.photoUrl);
    return {
      stage: 'street',
      title: attempts[view.role] || 'Inspect the facades along the street', detail: photo.caption,
      summary: 'Photo ' + view.attempt + ' · ' + photo.caption, photos: [photo], delay: 1050,
    };
  };

  const outlined = run.houses.filter(house => outlineOf(house)).length;
  const outlineSummary = outlined === run.houses.length ? `The selected area contains ${outlined} home outlines.`
    : `This stretch has ${run.houses.length} recorded entrances, including ${outlined} with roof outlines.`;
  const frames = [{ stage: 'locate', title: 'Locate the street', detail: 'Identify the street, postcode, and house number from the address.',
    summary: `Located ${example.street}.`, delay: 850 }];
  const checkpoints = [...new Set([0, Math.ceil(run.houses.length / 3), Math.ceil(run.houses.length * 2 / 3), run.houses.length])];
  for (const count of checkpoints) frames.push({
    stage: 'outline', title: 'Map the survey area from satellite imagery', detail: outlineSummary,
    summary: 'The survey area along the street is mapped.', revealed: count, delay: count ? 470 : 630,
  });

  frames.push(...streetFrames.map(frameFor));
  if (estimate) {
    const [before, after] = estimate.anchors;
    const direction = estimate.step < 0 ? 'decrease' : 'increase';
    const detail = `Home ${before.order} is No. ${before.plate} and home ${after.order} is No. ${after.plate}. `
      + `Numbers ${direction} by ${Math.abs(estimate.step)} per home, so home ${target.order} is marked ≈${estimate.plate}.`;
    frames.push({ stage: 'estimate', title: 'Estimate numbers along the row', detail, summary: 'The map shows verified and estimated numbers.',
      showRowNumbers: true, delay: 2400 });
  } else if (gatePhoto) {
    frames.push({ stage: 'gate', title: 'Find the corner home\'s gate',
      detail: target.gateBoundary.cue, summary: 'The gateposts and driveway match this home.', photos: [framePhoto(gatePhoto)], delay: 1550 });
  }

  const overview = framePhoto(shot.photoUrl);
  const closeup = framePhoto(crop);
  if (!estimate) frames.push({ stage: 'verify', title: 'Zoom in and verify the number on the gatepost',
    detail: `The photo shows where the gate and gatepost meet. The original and the close-up both read ${example.plate}.`,
    summary: `The original and the close-up both read ${example.plate}.`, photos: [overview, closeup], delay: 1500 });
  frames.push({ stage: 'complete', title: 'House number verified',
    detail: `The original gatepost photo and the close-up both read ${example.plate}. The number matches the entrance to home ${target.order}.`,
    summary: estimate ? `The original and the close-up both read ${example.plate}.` : undefined,
    showRowNumbers: Boolean(estimate), photos: [overview, closeup] });

  return { run, target, estimate, frames, photos: proofPhotos, originalCount: target.shots.filter(view => view.photoUrl).length };
}

export function addressDemoMapFeatures(demo, frame) {
  if (frame.stage === 'locate') return [];
  const lookingAtHouse = frame.stage !== 'outline';
  const { showRowNumbers } = frame;
  const found = frame.stage === 'complete';
  return demo.run.houses.slice(0, frame.revealed).map(house => {
    const selected = lookingAtHouse && house.id === demo.target.id;
    let outcome = showRowNumbers || (selected && found) ? houseOutcome(house) : null;
    if (selected && showRowNumbers && !found) outcome = { kind: 'predicted', plate: demo.estimate.plate };
    const confirmedPlate = outcome?.kind === 'confirmed' ? outcome.plate : undefined;
    const predictedPlate = outcome?.kind === 'predicted' ? outcome.plate : null;
    const selectedPoint = house.gateBoundary?.mapPoint || house.anchor;
    return {
      id: house.id, geometry: outlineOf(house), anchor: selected ? selectedPoint : house.anchor,
      street: house.street, preview: true, historical: !selected && !confirmedPlate && !predictedPlate,
      selected, readOnly: !selected || !found,
      order: selected || confirmedPlate || predictedPlate ? house.order : null,
      kind: predictedPlate ? 'predicted' : undefined,
      confirmedPlate, predictedPlate,
      primary: house.boundaryStatus === 'gate_only' ? house.gateBoundary?.mapPoint : null,
      uncertainEdges: house.gateBoundary?.uncertainEdges,
    };
  });
}
