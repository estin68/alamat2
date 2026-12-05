import { ui } from './appLanguage.js';
import { houseOutcome } from './surveyHouseOutcomes.js';
import { predictionEvidence } from './surveyPredictionVerification.js';

function frontagePhoto(reference) {
  if (!reference?.run || !/^[a-f0-9]{64}$/.test(reference.sha256 || '')) return null;
  return '/survey-evidence/' + encodeURIComponent(reference.run) + '/frontage/' + reference.sha256;
}

export function evidencePair(house) {
  const { kind, plate } = houseOutcome(house);
  const shots = house.shots || [];
  const result = house.result || {};
  const review = house.reviews?.findLast(entry => ['corrected', 'correct', 'unreadable', 'rejected'].includes(entry.action));
  const corrected = review?.action === 'corrected';
  if (review?.action === 'rejected') return { overview: null, crop: null };
  const observed = kind === 'confirmed' || kind === 'partial';
  const proof = observed && shots.find(shot => shot.attempt === (corrected ? review.attempt : result.attempt));
  const zoom = proof?.reading?.zoom;
  const ownership = proof?.reading?.belongs || (!corrected && result.ownershipVerified && result.readsAgreed);
  const sameRead = Boolean(proof && zoom && ownership && (!zoom.sourceDigest || zoom.sourceDigest === proof.sha256) && (kind === 'confirmed'
    ? zoom?.reason === 'confirmed' && zoom.literal === plate
    : zoom?.reason === 'partial_plate' && zoom.visiblePrefix === plate));
  const check = house.predictionVerification;
  const reverse = !corrected && kind === 'confirmed' && ['matched', 'corrected'].includes(check?.status)
    && predictionEvidence(house).find(view => view.literal === plate && view.crop);
  const gate = house.gateResult?.gateResolution;
  const resolved = gate?.status === 'distinct' && shots.find(shot => shot.attempt === gate.attempt && shot.sha256 === gate.sourceDigest);
  const boundary = house.gateBoundary;
  const ref = observed && !corrected && result.ownershipVerified && frontagePhoto(result.frontageReference);
  const trusted = shots.filter(shot => shot.photoUrl && shot.reading?.belongs && shot.reading.reason !== 'wrong_house');
  const targeted = shots.find(shot => shot.role === 'exterior' && shot.photoUrl && shot.reading?.reason !== 'wrong_house'
    && matchingGateView(boundary, shot.search?.gateReference));
  const overview = resolved?.photoUrl || (corrected && proof?.photoUrl) || targeted?.photoUrl || ref
    || trusted.find(shot => shot.role === 'exterior')?.photoUrl
    || frontagePhoto({run: boundary?.run, sha256: boundary?.views?.[0]?.sha256}) || reverse?.original || (sameRead && proof.photoUrl)
    || trusted[0]?.photoUrl;
  return { overview: overview || null, crop: (sameRead && zoom.photoUrl) || reverse?.crop || null };
}

function gateViews(boundary) {
  return [...(boundary?.pairingViews || []), ...(boundary?.views || [])];
}

export function gatePhotoUrls(boundary) {
  return [...new Set(gateViews(boundary).map(view => frontagePhoto({ run: boundary?.run, sha256: view.sha256 })).filter(Boolean))];
}

export function plateEvidencePhoto(house, pair) {
  const { kind, plate, reason } = houseOutcome(house);
  if (reason === 'saved_confirmation' || !['confirmed', 'partial'].includes(kind)) return null;
  if (pair.crop) return pair.crop;
  const review = house.reviews?.findLast(entry => entry.action !== 'located');
  const corrected = review?.action === 'corrected';
  const result = house.result;
  const proof = house.shots?.find(shot => shot.attempt === (corrected ? review.attempt : result?.attempt));
  if (corrected) return proof?.photoUrl || null;
  const read = proof?.reading;
  const literal = kind === 'partial' ? read?.visiblePrefix : read?.literal;
  if (proof?.photoUrl && read?.belongs && literal === plate) return proof.photoUrl;
  const sourceLiteral = kind === 'partial' ? result?.visiblePrefix : result?.plate;
  if (sourceLiteral === plate && result?.readsAgreed && result.ownershipVerified) return frontagePhoto(result.frontageReference);
  return null;
}

function matchingGateView(boundary, reference) {
  if (!reference || !reference.run || reference.run !== boundary?.run) return null;
  return gateViews(boundary).find(view => view.sha256 === reference.sha256 && ['leftPost', 'rightPost'].every(
    key => view[key]?.length === 2 && view[key].every((value, i) => value === reference[key]?.[i])));
}

export function photoGatePosts(house, src) {
  if (!src) return null;
  const boundary = house.gateBoundary;
  const archived = gateViews(boundary).find(view => frontagePhoto({run: boundary.run, sha256: view.sha256}) === src);
  const shot = house.shots?.find(shot => shot.photoUrl === src);
  const reference = shot?.search?.gateReference;
  const posts = archived ? [archived.leftPost, archived.rightPost]
    : matchingGateView(boundary, reference) && reference.photoPosts;
  if (posts?.length !== 2 || !posts.every(p => p?.length === 2 && p.every(n => Number.isFinite(n) && n >= 0 && n <= 1000))) return null;
  if (archived || shot?.search?.captureSource !== 'native') return posts;
  // The square Maps viewer uses zoom=log2(180/fov). Convert the static
  // perspective coordinates to its actual focal length before drawing.
  const fov = shot.pose?.fov;
  if (!Number.isFinite(fov) || fov <= 0 || fov >= 180) return null;
  const scale = 90 * Math.tan(fov * Math.PI / 360) / fov;
  return posts.map(point => point.map(value => Math.round(500 + (value - 500) * scale)));
}

export const cameraActionNames = {
  exterior: ui('取整户正面', 'Capture the full frontage'), capture: ui('拍摄街景', 'Take a Street View photo'), magnify: ui('放大牌面', 'Enlarge the number plate'),
  inspect: ui('检查门面', 'Inspect the frontage'), repair: ui('调整镜头', 'Adjust the camera'), native: ui('放大拍门牌', 'Zoom in on the house number'), reframe: ui('调整构图', 'Reframe'),
  move: ui('换机位', 'Change camera position'), finish_surface: ui('结束检查这处入口', 'Finish inspecting this entrance'),
};

export function cameraEventText(event) {
  const action = cameraActionNames[event.action] || ui('检查取景', 'Check camera view');
  const fov = Number.isFinite(event.fov) ? ' · ' + event.fov + '°' : '';
  return action + fov;
}

export function savedHousePhotos(house) {
  const photos = new Map();
  const add = (src, title, original) => {
    if (!src) return;
    if (!photos.has(src)) photos.set(src, { src, title, posts: photoGatePosts(house, src) });
    if (original) photos.get(src).original = original;
  };
  const { overview, crop } = evidencePair(house);
  add(overview, ui('本户门面', 'Home frontage'));
  add(crop, ui('门牌特写', 'House number close-up'));
  for (const shot of house.shots || []) {
    const title = ui(`第 ${shot.attempt} 张`, `Photo ${shot.attempt}`);
    const zoom = shot.reading?.zoom;
    const wrongHouse = shot.reading?.reason === 'wrong_house' && shot.photoUrl !== overview;
    const caption = wrongHouse ? title + ui(' · 疑似邻户', ' · Possibly a neighbouring home') : title;
    const detail = zoom?.sourceDigest && zoom.sourceDigest !== shot.sha256 ? null : zoom;
    add(shot.photoUrl, caption);
    add(detail?.photoUrl, caption + ui(' · 门牌特写', ' · House number close-up'), shot.photoUrl);
    add(detail?.detailUrl, caption + ui(' · 放大取景原图', ' · Original zoomed view'));
  }
  const gate = house.gateBoundary;
  for (const [index, src] of gatePhotoUrls(gate).entries()) {
    add(src, ui(`大门定位 · 机位 ${index + 1}`, `Gate location · Viewpoint ${index + 1}`));
  }
  add(frontagePhoto(house.result?.frontageReference), ui('门牌归属原图', 'Original house number ownership evidence'));
  for (const shot of predictionEvidence(house)) add(shot.crop, ui(`第 ${shot.attempt} 张 · 门牌复查特写`, `Photo ${shot.attempt} · House number verification close-up`), shot.original);
  return [...photos.values()];
}
