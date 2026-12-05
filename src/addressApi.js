export const HOUSE_NUMBER = /^[0-9]{1,8}[A-Z]?$/;
export const PHOTO_SURFACES = {
  plaque: 'Number plaque', pillar: 'Gatepost', door: 'Door', gate: 'Gate', wall: 'Wall',
  mailbox: 'Mailbox', bin: 'Bin', other: 'Other object',
};
const PHOTO_ASSOCIATIONS = ['target', 'uncertain', 'neighbor'];
const PHOTO_TYPES = ['image/jpeg', 'image/png'];
const PHOTO_ORDER = new Intl.Collator(undefined, { numeric: true });
const ADDRESS_QUERY_NUMBER = /(?:^|[^\p{L}\p{N}])(?:(no\b\.?|nombor\b)\s*)?([0-9]{1,8}[a-z]?)(?=[^\p{L}\p{N}]|$)/giu;
const POSTCODE = /^[0-9]{5}$/;
const ADDRESS_AREA = String.raw`(?:jalan|jln|lorong|lrg|persiaran|lebuh|taman|tmn|kampung|kg|bandar|pekan)\.?\s+`;
const ADDRESS_AREA_NAME = new RegExp(String.raw`\b${ADDRESS_AREA}[\p{L}0-9]`, 'iu');
const NUMBERED_AREA_NAME = new RegExp(
  String.raw`\b${ADDRESS_AREA}(?:(?!(?:no|nombor)\b)[\p{L}\p{M}'’-]+\s+)*[0-9]{1,4}[a-z]?(?:/[0-9]{1,4}[a-z]?)*(?=[^\p{L}\p{N}]|$)`,
  'giu',
);

export function addressQueryReadiness(text) {
  const normalized = text.normalize('NFKC');
  // A number within a road or locality name does not identify a house.
  const numbers = [...normalized.replace(NUMBERED_AREA_NAME, ' ').matchAll(ADDRESS_QUERY_NUMBER)];
  const hasPostcode = numbers.some(([, marker, number]) => !marker && POSTCODE.test(number));
  const hasHouseNumber = numbers.some(([, marker, number]) => marker || !POSTCODE.test(number));
  if (!hasHouseNumber) return null;
  if (!ADDRESS_AREA_NAME.test(normalized) && !numbers.some(([, marker]) => marker)) {
    // Route shorthand through the address service on submit. Point-of-interest
    // queries such as "KLIA 2 64000" still use place search.
    return hasPostcode && /^[0-9]{1,8}[a-z]?[\s,]/i.test(normalized.trim()) && /\p{L}/u.test(normalized)
      ? 'short_address' : null;
  }
  return hasPostcode ? 'ready' : 'missing_postcode';
}

export function mapRangeReadiness(text) {
  const normalized = text.normalize('NFKC').trim();
  if (!ADDRESS_AREA_NAME.test(normalized)) return null;
  const address = addressQueryReadiness(normalized);
  const postcode = [...normalized.replace(NUMBERED_AREA_NAME, ' ').matchAll(ADDRESS_QUERY_NUMBER)]
    .some(([, marker, number]) => !marker && POSTCODE.test(number));
  if (!postcode || address === 'missing_postcode') return 'missing_postcode';
  return 'ready';
}

export async function requestAddress(path, payload, signal) {
  let response;
  try {
    response = await fetch(`/api/addresses/${path}`, {
      method: 'POST', body: JSON.stringify(payload), headers: { 'Content-Type': 'application/json' },
      signal: AbortSignal.any([signal, AbortSignal.timeout(65_000)]),
    });
  } catch (error) {
    if (signal.aborted) throw error;
    throw new Error('Could not connect to the address service. Start it with npm run addresses:server.');
  }
  const result = await response.json().catch(() => ({}));
  if (!response.ok || !result || typeof result !== 'object' || Array.isArray(result) || !Object.keys(result).length) {
    const message = typeof result?.error === 'string' ? result.error : result?.error?.message;
    const failure = new Error(message ?? 'Could not load the address service data. Start the service with npm run addresses:server.');
    failure.status = response.status;
    throw failure;
  }
  return result;
}

// Derived camera timeouts must keep the same stop control and request ledger.
const surveyJobs = new WeakMap();

export function bindSurveyJob(signal, job) {
  surveyJobs.set(signal, job);
  return signal;
}

export function surveyTimeout(signal, ms) {
  const bounded = AbortSignal.any([signal, AbortSignal.timeout(ms)]);
  const owner = surveyJobs.get(signal);
  return owner ? bindSurveyJob(bounded, owner) : bounded;
}

export async function dispatchSurveyGoogle(signal, send) {
  signal.throwIfAborted();
  const job = surveyJobs.get(signal);
  if (job) {
    const reply = await requestAddress('investigate', { operation: 'browser-google', jobId: job.id }, signal);
    if (reply.status !== 'reserved') job.stop(reply.reason || 'survey_stopped');
    signal.throwIfAborted();
  }
  return send();
}

export function validatePhoto(file) {
  if (!PHOTO_TYPES.includes(file.type)) throw new Error('Choose a JPG or PNG photo.');
  if (file.size > 8_000_000) throw new Error('Choose a JPG or PNG photo smaller than 8 MB.');
}

async function encodePhoto(file, signal) {
  validatePhoto(file);
  const image = await new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result.split(',')[1]);
    reader.onerror = () => reject(new Error('The photo could not be read.'));
    reader.readAsDataURL(file);
  });
  signal.throwIfAborted();
  return image;
}

export async function fetchStreetImage(url, signal) {
  const response = await dispatchSurveyGoogle(signal, () => fetch(url, {
    cache: 'no-store', credentials: 'omit', signal: AbortSignal.any([signal, AbortSignal.timeout(12000)]),
  }));
  if (response.status === 404) return null;
  if (!response.ok) throw new Error('The Street View photo is unavailable.');
  const photo = await response.blob();
  if (!PHOTO_TYPES.includes(photo.type) || photo.size > 2_000_000) throw new Error('Street View returned an invalid photo.');
  return encodePhoto(photo, signal);
}

export async function readStreetFrame(url, street, signal, { enhance = false, vision = false, retainFrame = false,
  jobId = surveyJobs.get(signal)?.id } = {}) {
  let image;
  try {
    image = await fetchStreetImage(url, signal);
  } catch {
    signal.throwIfAborted();
    return { status: 'frame_failed' };
  }
  if (!image) return { status: 'frame_unavailable' };
  const result = await requestAddress('read-street-frame', { street, image, ...(enhance ? { enhance } : {}),
    ...(vision ? { vision, jobId } : {}) }, signal);
  return retainFrame ? { ...result, image } : result;
}

export async function attachAddressPhoto(file, target, signal) {
  const image = await encodePhoto(file, signal);
  return requestAddress('address-photo', { ...target, image }, signal);
}

export async function readHousePhoto(file, signal) {
  const image = await encodePhoto(file, signal);
  const { number, candidates = [] } = await requestAddress('read-number', { image, profile: 'frontage' }, signal);
  const validNumber = (value) => value === null || (typeof value === 'string' && HOUSE_NUMBER.test(value));
  if (!validNumber(number) || !Array.isArray(candidates) || candidates.length > 10 || candidates.some((clue) =>
    !clue || !validNumber(clue.number) || !validNumber(clue.alternate) || !Object.hasOwn(PHOTO_SURFACES, clue.surface)
    || !PHOTO_ASSOCIATIONS.includes(clue.association) || !['address_mark', 'other_text'].includes(clue.role)
    || typeof clue.readFromCrop !== 'boolean'
    || (clue.cropRejected !== undefined && typeof clue.cropRejected !== 'boolean')
    || !clue.image?.startsWith?.('data:image/jpeg;base64,')
  )) {
    throw new Error('The address service returned an invalid number reading.');
  }
  return { number, candidates };
}

export function pairHousePhotos(houses, files, reverse) {
  if (files.length !== houses.length) return [];
  const photos = files.toSorted((a, b) => PHOTO_ORDER.compare(a.name, b.name));
  if (reverse) photos.reverse();
  return houses.map((house, index) => ({ house, file: photos[index] }));
}
